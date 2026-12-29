"""Valid data that some services refuse, sent rarely so that most requests are still accepted."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Generic, TypeVar

from hypothesis.strategies import SearchStrategy

if TYPE_CHECKING:
    from hypothesis.internal.conjecture.data import ConjectureData

T = TypeVar("T")
_RARE_SHARE = 0.1


class RarelyFrom(SearchStrategy, Generic[T]):
    """Values from `rare` in a small share of draws, and from `usual` in the others."""

    # A gate drawn as a number makes Hypothesis repeat the simplest value of `usual` far more often.

    def __init__(self, rare: SearchStrategy[T], usual: SearchStrategy[T]) -> None:
        super().__init__()
        self.rare = rare
        self.usual = usual

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return recur(self.usual)

    def do_draw(self, data: ConjectureData) -> T:
        # Shrinking prefers `False`, so a shrunk value is rare only if the failure needs that.
        return data.draw(self.rare if data.draw_boolean(_RARE_SHARE) else self.usual)
