"""Arrays and objects that may require many values, drawn within the budget all values of a test case share."""

from __future__ import annotations

import enum
import math
import threading
from dataclasses import dataclass, field
from itertools import chain, islice
from typing import TYPE_CHECKING, TypeVar, cast
from weakref import WeakKeyDictionary

from hypothesis import strategies as st
from hypothesis._settings import local_settings
from hypothesis.errors import Unsatisfiable
from hypothesis.strategies._internal.lazy import unwrap_strategies

from schemathesis.core import INTERNAL_BUFFER_SIZE, MAX_DRAWN_ARRAY_ITEMS
from schemathesis.core.transforms import separate_copy
from schemathesis.generation.hypothesis.examples import default_settings, generate_many, generate_one

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from hypothesis.internal.conjecture.data import ConjectureData
    from hypothesis.strategies import SearchStrategy

T = TypeVar("T")

# Values in the copies that one list holds. Only items that nest long lists themselves need more, and those multiply at
# every level until they exhaust the memory.
MAX_COPIED_VALUES = INTERNAL_BUFFER_SIZE * 64

# Items Hypothesis draws on average for a list of at least one item.
SHORT_LIST_SIZE = 6

# Part of a test case's budget that required values may use, and the part of what is left of it for one long list.
REQUIRED_VALUES_SHARE = 1 / 4
ONE_LIST_SHARE = 1 / 8
# Shared items only have to differ from each other.
SHARED_ITEM_SHARE = 1 / 64
# High enough for most lists to use their share.
MORE_ITEMS_PROBABILITY = 0.99


class _Nesting(enum.Enum):
    """Whether items shared by all test cases may nest long lists of different items."""

    AVOIDED = enum.auto()
    ALLOWED = enum.auto()


@dataclass(slots=True)
class _Draw:
    """What arrays and objects may hold while a test case or a value shared by test cases is drawn."""

    # `None` unless items of one list are drawn.
    nesting: _Nesting | None = None
    # Shared items are copied into every list, so a list nested in them may hold only a part of the values.
    max_values: int = MAX_COPIED_VALUES
    # Nested lists that got too few items.
    too_short: list[_DistinctItems] = field(default_factory=list)
    # Whether some list needed more values than allowed.
    is_too_large: bool = False

    def refuse_above_limit(self, data: ConjectureData, values: float) -> None:
        if values > self.max_values:
            self.is_too_large = True
            data.mark_overrun()

    def add_copies(self, data: ConjectureData, values: float) -> None:
        self.refuse_above_limit(data, values)
        total = _current.copied_values[data] = _current.copied_values.get(data, 0) + values
        if total > MAX_COPIED_VALUES:
            self.is_too_large = True
            data.mark_overrun()


class _CurrentDraw(threading.local):
    def __init__(self) -> None:
        self.draw = _Draw()
        # Values copied into each test case or shared value that is being drawn.
        self.copied_values: WeakKeyDictionary[ConjectureData, float] = WeakKeyDictionary()


# Shared items are drawn in a separate Hypothesis test, so its strategies cannot get this as an argument.
_current = _CurrentDraw()
# One lock for all lists: two threads could otherwise wait for each other on lists that nest one another.
_shared_draw_lock = threading.RLock()


def lists_of(
    element: SearchStrategy[T],
    *,
    key: Callable[[T], object],
    is_unique: bool,
    min_size: int = 0,
    max_size: int | None = None,
    listed: Callable[[], list[T] | None] | None = None,
) -> SearchStrategy[list[T]]:
    """Like `st.lists`, but a large `min_size` costs about as much as a short list.

    Items with equal keys are the same value. `listed` returns every value of `element` when there are few enough of them
    to list.
    """
    drawn = st.lists(element, min_size=min_size, max_size=max_size, unique_by=key if is_unique else None)
    if min_size <= 1 or min_size > INTERNAL_BUFFER_SIZE:
        # `st.lists` reports a `min_size` above the buffer size as an error.
        return drawn
    longest = min_size + MAX_DRAWN_ARRAY_ITEMS
    if max_size is not None:
        longest = min(longest, max_size)
    lengths = st.integers(min_size, longest)
    long: SearchStrategy[list[T]]
    if is_unique:
        long = _DistinctItems(element, key, lengths, min_size, listed)
    else:
        long = _RepeatedItems(element, lengths, min_size)
    return long if min_size > MAX_DRAWN_ARRAY_ITEMS else _UntilSpent(drawn, long)


def subsets_of(keys: list[str], *, min_size: int, max_size: int) -> SearchStrategy[set[str]]:
    """Like `st.sets` of `keys`, but a large `min_size` costs about as much as a small set."""
    drawn = st.sets(st.sampled_from(keys), min_size=min_size, max_size=max_size)
    if min_size <= 1:
        return drawn
    window = _window(keys, min_size, max_size)
    return window if min_size > MAX_DRAWN_ARRAY_ITEMS else _UntilSpent(drawn, window)


@st.composite
def _window(draw: st.DrawFn, keys: list[str], min_size: int, max_size: int) -> set[str]:
    """Neighbouring keys from a random position on, and a few keys from anywhere."""
    start = draw(st.integers(0, len(keys) - 1))
    chosen = set(islice(chain(keys[start:], keys), min_size))
    if max_size > min_size:
        chosen |= draw(st.sets(st.sampled_from(keys), max_size=min(max_size - min_size, MAX_DRAWN_ARRAY_ITEMS)))
    return chosen


def dictionaries_of(values: dict[str, SearchStrategy[T]]) -> SearchStrategy[dict[str, T]]:
    """Like `st.fixed_dictionaries`, but many keys cost no more than a part of the budget."""
    keys = list(values)
    required = _RequiredValues(list(values.values())).map(lambda drawn: dict(zip(keys, drawn, strict=True)))
    if len(values) > MAX_DRAWN_ARRAY_ITEMS:
        return required
    drawn = st.fixed_dictionaries(values)
    return _UntilSpent(drawn, required) if len(values) > 1 else drawn


def tuples_of(elements: Sequence[SearchStrategy[T]]) -> SearchStrategy[tuple[T, ...]]:
    """Like `st.tuples`, but many elements cost no more than a part of the budget."""
    required = _RequiredValues(elements)
    if len(elements) > MAX_DRAWN_ARRAY_ITEMS:
        return required
    drawn = st.tuples(*elements)
    return _UntilSpent(drawn, required) if len(elements) > 1 else drawn


def _is_spent(data: ConjectureData) -> bool:
    """Whether required values used their part of the budget."""
    share = REQUIRED_VALUES_SHARE if _current.draw.nesting is None else SHARED_ITEM_SHARE
    return data.length >= data.max_length * share


def _length(data: ConjectureData, lengths: SearchStrategy[int], min_size: int) -> int:
    return min_size if _is_spent(data) else data.draw(lengths)


class _UntilSpent(st.SearchStrategy[T]):
    """Values from `usual`, or from `frugal` once required values used their part of the budget."""

    def __init__(self, usual: SearchStrategy[T], frugal: SearchStrategy[T]) -> None:
        super().__init__()
        self.usual = usual
        self.frugal = frugal

    def do_validate(self) -> None:
        self.usual.validate()

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return recur(self.usual)

    def calc_label(self) -> int:
        return self.usual.label

    def do_draw(self, data: ConjectureData) -> T:
        if _is_spent(data):
            return data.draw(self.frugal)
        # Drawn in place of this strategy, so Hypothesis explores the values as if they came from `usual` itself.
        # `unwrap_strategies` has no annotations.
        return unwrap_strategies(self.usual).do_draw(data)  # type: ignore[no-untyped-call]


# The simplest value of a strategy and its size, or `None` when the strategy has to be drawn as usual.
_simplest: WeakKeyDictionary[SearchStrategy, tuple[object, int] | None] = WeakKeyDictionary()


class _RequiredValues(st.SearchStrategy[tuple[T, ...]]):
    """One value of each element: drawn while the budget allows, otherwise copies of the simplest ones."""

    def __init__(self, elements: Sequence[SearchStrategy[T]]) -> None:
        super().__init__()
        self.elements = elements

    def do_validate(self) -> None:
        for element in self.elements:
            element.validate()

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return any(recur(element) for element in self.elements)

    def do_draw(self, data: ConjectureData) -> tuple[T, ...]:
        count = len(self.elements)
        # The budget may end before the last element, so each of them comes first sometimes.
        start = data.draw(st.integers(0, count - 1))
        # At least one is drawn, so objects in a list of different items differ.
        values = [data.draw(self.elements[start])]
        values += [
            _drawn_or_simplest(data, element) for element in chain(self.elements[start + 1 :], self.elements[:start])
        ]
        split = count - start
        return (*values[split:], *values[:split])


def _drawn_or_simplest(data: ConjectureData, element: SearchStrategy[T]) -> T:
    simplest = _simplest_value(element) if _is_spent(data) else None
    if simplest is None:
        return data.draw(element)
    value, size = simplest
    _current.draw.add_copies(data, size)
    return cast("T", separate_copy(value))


def _simplest_value(element: SearchStrategy) -> tuple[object, int] | None:
    with _shared_draw_lock:
        if element not in _simplest:
            # While it is drawn, it may reach the same element again.
            _simplest[element] = None
            try:
                # Inside another test, Hypothesis reads the permission to nest tests from the current default settings.
                with local_settings(default_settings()):
                    value = generate_one(element)
            except Unsatisfiable:
                # Drawing it as usual reports the reason.
                return None
            finally:
                del _simplest[element]
            _simplest[element] = value, _size(value)
        return _simplest[element]


class _RepeatedItems(st.SearchStrategy[list[T]]):
    """As many drawn items as the budget allows, and copies of the smallest one to reach the length."""

    def __init__(self, element: SearchStrategy[T], lengths: SearchStrategy[int], min_size: int) -> None:
        super().__init__()
        self.min_size = min_size
        self.element = element
        self.short_list = st.lists(element, min_size=1, max_size=MAX_DRAWN_ARRAY_ITEMS)
        self.lengths = lengths

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return recur(self.short_list)

    def do_draw(self, data: ConjectureData) -> list[T]:
        length = _length(data, self.lengths, self.min_size)
        items = _within_budget(data, self.element, self.short_list)[:length]
        missing = length - len(items)
        smallest = min(items, key=_size)
        _current.draw.add_copies(data, missing * _size(smallest))
        return items + [separate_copy(smallest) for _ in range(missing)]


class _DistinctItems(st.SearchStrategy[list[T]]):
    """Different items: as many as the budget allows, and others drawn once and shared by all test cases."""

    def __init__(
        self,
        element: SearchStrategy[T],
        key: Callable[[T], object],
        lengths: SearchStrategy[int],
        min_size: int,
        listed: Callable[[], list[T] | None] | None,
    ) -> None:
        super().__init__()
        self.element = element
        self.key = key
        self.lengths = lengths
        self.min_size = min_size
        self.listed = listed
        self.short_list = _short_list(element, key)
        self._shared: dict[object, T] | None = None
        self._shared_size: float = 0
        self._is_drawing_shared = False

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return recur(self.short_list)

    def do_draw(self, data: ConjectureData) -> list[T]:
        nesting = _current.draw.nesting
        if nesting is _Nesting.AVOIDED or (nesting is _Nesting.ALLOWED and self._is_drawing_shared):
            data.mark_invalid("nests a long list")
        with _shared_draw_lock:
            if self._shared is None:
                self._is_drawing_shared = True
                try:
                    self._shared = self._draw_shared()
                finally:
                    self._is_drawing_shared = False
            shared = self._shared
        _current.draw.add_copies(data, self._shared_size)
        if len(shared) < self.min_size:
            data.mark_invalid("not enough distinct items")
        length = _length(data, self.lengths, self.min_size)
        items = {self.key(item): item for item in _within_budget(data, self.element, self.short_list)}
        others = (separate_copy(item) for key, item in shared.items() if key not in items)
        return list(islice(chain(items.values(), others), length))

    def _draw_shared(self) -> dict[object, T]:
        values = None if self.listed is None else self.listed()
        if values is not None:
            # Random draws would take long to find the last of them.
            return {self.key(value): value for value in values}
        shared: dict[object, T] = {}
        outer = _current.draw
        draw = _current.draw = _Draw(max_values=outer.max_values // self.min_size)
        try:
            # Recursive items without nested long lists stay small.
            for draw.nesting in _Nesting:
                try:
                    # Inside another test, Hypothesis reads the permission to nest tests from the current default settings.
                    with local_settings(default_settings()):
                        self._add_shared(shared)
                    break
                except Unsatisfiable:
                    # No more different items.
                    continue
        finally:
            _current.draw = outer
        for nested in draw.too_short:
            # They may have enough items when this list is not being drawn.
            nested._shared = None
        self._shared_size = sum(map(_size, shared.values()))
        if len(shared) < self.min_size:
            if draw.is_too_large:
                self._shared_size = math.inf
            if outer.nesting is not None:
                outer.too_short.append(self)
        return shared

    def _add_shared(self, shared: dict[object, T]) -> None:
        """Draw new items until there are enough of them."""
        seed = 0
        while (missing := self.min_size - len(shared)) > 0:
            # A test must not change what it draws from, so items drawn in this round are excluded from the next one.
            short_list = _short_list(self.element.filter(self._not_in(frozenset(shared))), self.key)
            for items in generate_many(short_list, max_examples=-(-2 * missing // SHORT_LIST_SIZE), seed=seed):
                for item in items:
                    shared.setdefault(self.key(item), item)
            seed += 1

    def _not_in(self, known: frozenset[object]) -> Callable[[T], bool]:
        return lambda item: self.key(item) not in known


def _short_list(element: SearchStrategy[T], key: Callable[[T], object]) -> SearchStrategy[list[T]]:
    """A few different items; unlike single draws, it skips the values that `element` filters out."""
    return st.lists(element, min_size=1, max_size=MAX_DRAWN_ARRAY_ITEMS, unique_by=key)


def _within_budget(data: ConjectureData, element: SearchStrategy[T], short_list: SearchStrategy[list[T]]) -> list[T]:
    """Drawn items that leave most of the budget to other values."""
    if _is_spent(data):
        return [data.draw(element)]
    items = data.draw(short_list)
    if _current.draw.nesting is not None:
        # A few items are enough to tell shared items apart.
        return items
    limit = data.length + (data.max_length * REQUIRED_VALUES_SHARE - data.length) * ONE_LIST_SHARE
    # The simplest choice is to stop, so failing requests shrink to a few different items.
    while data.length < limit and data.draw_boolean(MORE_ITEMS_PROBABILITY):
        items.extend(data.draw(short_list))
    return items


def _size(value: object) -> int:
    """How many values the value holds, itself included."""
    if isinstance(value, dict):
        return 1 + sum(map(_size, value.values()))
    if isinstance(value, (list, tuple)):
        return 1 + sum(map(_size, value))
    return 1
