"""Text of a requested length, for formats made of several parts."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, AnyStr

from hypothesis import strategies as st

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

# Longer text repeats its beginning, as drawing every character would outgrow the generation buffer.
_LONGEST_DRAWN_TEXT = 64
# How many lengths above `minLength` to use when no usual value is that long.
_EXTRA_LENGTHS = 10


@dataclass(frozen=True, slots=True)
class Part:
    """A piece of text that exists in every length between `shortest` and `longest`."""

    shortest: int
    longest: int
    of_length: Callable[[int], SearchStrategy[str]]


@lru_cache
def one_of_texts(*texts: str) -> Part:
    """One of the given texts, which cover every length between the shortest and the longest."""
    by_length: dict[int, list[str]] = {}
    for text in texts:
        by_length.setdefault(len(text), []).append(text)
    strategies = {length: st.sampled_from(options) for length, options in by_length.items()}
    return Part(min(strategies), max(strategies), strategies.__getitem__)


def fixed(length: int, strategy: SearchStrategy[str]) -> Part:
    """Text that always has the same length."""
    return Part(length, length, lambda _: strategy)


def characters(alphabet: str | SearchStrategy[str], shortest: int, longest: int) -> Part:
    return Part(shortest, longest, lambda length: _text_of_length(alphabet, length))


@lru_cache(maxsize=1024)
def _text_of_length(alphabet: str | SearchStrategy[str], length: int) -> SearchStrategy[str]:
    drawn = min(length, _LONGEST_DRAWN_TEXT)
    text = st.text(alphabet, min_size=drawn, max_size=drawn)
    return text if drawn == length else text.map(lambda value: repeat_to_length(value, length))


def repeat_to_length(value: AnyStr, length: int) -> AnyStr:
    return (value * (length // len(value) + 1))[:length]


def bytes_within(low: int, high: int) -> SearchStrategy[bytes]:
    if low <= _LONGEST_DRAWN_TEXT:
        return st.binary(min_size=low, max_size=high)
    drawn = st.binary(min_size=_LONGEST_DRAWN_TEXT, max_size=_LONGEST_DRAWN_TEXT)
    return st.builds(repeat_to_length, drawn, st.integers(low, high))


def usual_lengths(low: int, high: float, usual: int) -> tuple[int, int]:
    """The length range without values longer than `usual`, unless `low` requires them."""
    return low, int(min(high, usual if low <= usual else low + _EXTRA_LENGTHS))


def text_within(shapes: Sequence[Sequence[Part]], low: int, high: int) -> SearchStrategy[str] | None:
    """Text in one of `shapes`, each a sequence of parts, or `None` when no shape has a length in the range."""
    fitting = []
    for parts in shapes:
        shortest = max(low, sum(part.shortest for part in parts))
        longest = min(high, sum(part.longest for part in parts))
        if shortest <= longest:
            fitting.append(_joined(parts, shortest, longest))
    return st.one_of(fitting) if fitting else None


@st.composite
def _joined(draw: st.DrawFn, parts: Sequence[Part], low: int, high: int) -> str:
    # Each part takes a length that leaves the remaining parts able to fill the rest, so every draw fits.
    shortest = sum(part.shortest for part in parts)
    longest = sum(part.longest for part in parts)
    written = []
    for part in parts:
        shortest -= part.shortest
        longest -= part.longest
        length = part.shortest
        if part.shortest != part.longest:
            length = draw(st.integers(max(part.shortest, low - longest), min(part.longest, high - shortest)))
        low -= length
        high -= length
        written.append(draw(part.of_length(length)))
    return "".join(written)
