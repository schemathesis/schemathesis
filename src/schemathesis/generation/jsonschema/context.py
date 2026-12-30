from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    import jsonschema_rs
    from hypothesis.strategies import SearchStrategy

    from schemathesis.core.jsonschema.patterns import NegatedProperties
    from schemathesis.generation.jsonschema.strategy import _Node


@dataclass(slots=True, frozen=True)
class Alphabet:
    """Character-set control for generated strings and property names."""

    allow_x00: bool = True
    codec: str | None = "utf-8"
    max_codepoint: int | None = None
    exclude_characters: str = ""
    # Whether a generated string may start or end with whitespace; header values cannot. Applied as a filter on each
    # string strategy.
    allow_surrounding_whitespace: bool = True
    # Minimum length of a generated key; header names cannot be empty.
    min_name_length: int = 0
    # Characters allowed in generated keys, when keys have stricter rules than values.
    name_characters: str | None = None
    # Characters generated keys never contain, on top of `exclude_characters`.
    exclude_name_characters: str = ""
    # What a negated Unicode property in the pattern rules out.
    negated: NegatedProperties | None = None

    def as_strategy(self) -> SearchStrategy[str]:
        return _characters(self.allow_x00, self.codec, self.max_codepoint, self.exclude_characters, self.negated)

    def names_as_strategy(self) -> SearchStrategy[str]:
        if self.name_characters is None:
            return _characters(
                self.allow_x00, self.codec, self.max_codepoint, self.exclude_characters + self.exclude_name_characters
            )
        return _sampled_characters(self.name_characters)

    def allows_name(self, name: str) -> bool:
        return len(name) >= self.min_name_length and not any(
            character in name for character in self.exclude_name_characters
        )


@lru_cache
def _sampled_characters(characters: str) -> SearchStrategy[str]:
    from hypothesis import strategies as st

    return st.sampled_from(characters)


def _characters(
    allow_x00: bool,
    codec: str | None,
    max_codepoint: int | None,
    exclude_characters: str,
    negated: NegatedProperties | None = None,
) -> SearchStrategy[str]:
    from hypothesis import strategies as st

    if not allow_x00 and "\x00" not in exclude_characters:
        exclude_characters += "\x00"
    # Lone surrogates cannot be encoded for the wire.
    exclude_categories: tuple[str, ...] = () if codec is not None else ("Cs",)
    include_characters = ""
    if negated is not None:
        exclude_categories += negated.categories
        include_characters = "".join(
            character
            for character in negated.latin.encode(codec or "utf-8", "ignore").decode(codec or "utf-8")
            if character not in exclude_characters and (max_codepoint is None or ord(character) <= max_codepoint)
        )
    return st.characters(
        codec=codec,
        max_codepoint=max_codepoint,
        exclude_characters=exclude_characters,
        include_characters=include_characters,
        # Hypothesis types categories as literals, and these are read from a pattern.
        exclude_categories=exclude_categories or None,  # type: ignore[arg-type]
    )


@dataclass(frozen=True, slots=True)
class FormatLengths:
    """The lengths one format generator can produce."""

    shortest: int
    longest: int
    # A generator limited to a length range, when the format supports it.
    within: Callable[[int, float], SearchStrategy[str] | None] | None = None

    def allows(self, low: int, high: float) -> bool:
        """Whether some value has a length in the range."""
        if self.within is not None:
            return self.within(low, high) is not None
        return low <= self.longest and high >= self.shortest


@dataclass(slots=True)
class StrategyContext:
    """Shared configuration threaded through `from_schema`."""

    # The whole document, which `#` refers to.
    root: jsonschema_rs.CanonicalSchema
    alphabet: Alphabet = field(default_factory=Alphabet)
    # Values for `format`, by name. Names absent here are annotations and do not constrain generation.
    formats: dict[str, SearchStrategy] = field(default_factory=dict)
    # What each generator above reaches, where the caller knows it.
    format_lengths: dict[str, FormatLengths] = field(default_factory=dict)
    cache: dict[jsonschema_rs.CanonicalSchema, _Node] = field(default_factory=dict)
    # Placeholders for `$ref` targets being built, by URI.
    pending: dict[str, SearchStrategy] = field(default_factory=dict)
    # Whether a `$ref` pointed back to a schema still being built.
    cyclic: bool = False
    # `$ref` targets resolved while merging an `allOf`, so a recursive one is not expanded again.
    followed_refs: set[str] = field(default_factory=set)
    # Placeholders for merged `allOf` schemas being built, so reaching one again stops there.
    merging: dict[jsonschema_rs.CanonicalSchema, SearchStrategy] = field(default_factory=dict)
    # Schemas under `not` whose negation is being built, so a `not` that reaches itself again is detected.
    negating: set[jsonschema_rs.CanonicalSchema] = field(default_factory=set)
    # Whether integers may be generated as whole floats like `2.0`; only JSON keeps `2` and `2.0` apart.
    whole_floats: bool = False

    @property
    def building_cycle(self) -> bool:
        """Whether a placeholder stands for a strategy still being built, so `is_empty` must not be called yet."""
        return bool(self.pending or self.merging)
