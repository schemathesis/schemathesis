"""Generators for XML Schema built-in types that JSON Schema has no keyword for."""

from __future__ import annotations

from base64 import b64encode
from datetime import datetime
from functools import cache
from typing import TYPE_CHECKING

import jsonschema_rs

from schemathesis.generation.jsonschema.builder import build
from schemathesis.generation.jsonschema.context import Alphabet, FormatLengths

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.core.jsonschema.types import JsonSchema, JsonValue

PREFIX = "xsd-"
TOKEN = f"{PREFIX}token"
NMTOKEN = f"{PREFIX}NMTOKEN"
# Characters XML 1.0 cannot carry, even as character references.
FORBIDDEN_CHARACTERS = "".join(map(chr, [*range(9), 11, 12, *range(14, 32), 0xFFFE, 0xFFFF]))
# Types that take the generator of another type.
_ALIASES = {
    "normalizedString": "token",
    "QName": "NCName",
    "dateTimeStamp": "dateTime",
    "dayTimeDuration": "duration",
    "anySimpleType": "token",
    "anyAtomicType": "token",
}
_NAME_START = "A-Za-z_"
_NAME_REST = r"A-Za-z0-9._\-"
# What values of the types are, for schemas that have a pattern of their own in place of a format.
_NCNAME = f"^[{_NAME_START}][{_NAME_REST}]*$"
LEXICAL_PATTERNS = {
    "language": "^[a-zA-Z]{1,8}(?:-[a-zA-Z0-9]{1,8})*$",
    "NMTOKEN": f"^[{_NAME_REST}:]+$",
    "Name": f"^[{_NAME_START}:][{_NAME_REST}:]*$",
    "NCName": _NCNAME,
    "ID": _NCNAME,
    "QName": _NCNAME,
}


def name_for(builtin: str, primitive: str) -> str:
    """Format name for a built-in type, or for the primitive type it restricts when it has no generator of its own."""
    known = _generators()
    candidates = (builtin, _ALIASES.get(builtin), primitive, _ALIASES.get(primitive))
    return next(name for name in map(f"{PREFIX}{{}}".format, candidates) if name in known)


def alphabet(*, allow_x00: bool = True, codec: str | None = "utf-8") -> Alphabet:
    return Alphabet(allow_x00=allow_x00, codec=codec or "utf-8", exclude_characters=FORBIDDEN_CHARACTERS)


def message_values(schema: JsonSchema, characters: Alphabet) -> SearchStrategy[JsonValue]:
    """Values a message schema allows, with strings XML can carry."""
    return build(
        schema,
        draft=jsonschema_rs.Draft202012,
        formats=_generators(),
        format_lengths=_lengths(),
        alphabet=characters,
    )


@cache
def _generators() -> dict[str, SearchStrategy[str]]:
    from hypothesis import strategies as st

    word = st.text(st.characters(min_codepoint=33, max_codepoint=0x24F, exclude_categories=["Cc", "Z"]), min_size=1)
    zone = st.sampled_from(["", "Z", "+02:00", "-05:30"])
    years = st.integers(1, 9999)
    months = st.integers(1, 12)
    # Days every month has.
    days = st.integers(1, 28)
    generators = {
        "token": st.lists(word, max_size=3).map(" ".join),
        "language": st.sampled_from(["en", "en-US", "de-AT", "fr"]),
        "NMTOKEN": st.from_regex(f"[{_NAME_REST}:]+", fullmatch=True),
        "Name": st.from_regex(f"[{_NAME_START}:][{_NAME_REST}:]*", fullmatch=True),
        "NCName": st.from_regex(f"[{_NAME_START}][{_NAME_REST}]*", fullmatch=True),
        # Unique within a message.
        "ID": st.uuids().map(lambda value: f"id-{value.hex}"),
        "anyURI": st.from_regex(r"https://[a-z]{1,10}\.example/[a-z0-9]{0,10}", fullmatch=True),
        "dateTime": st.builds(
            lambda moment, suffix: f"{moment.isoformat()}{suffix}",
            st.datetimes(min_value=datetime(1, 1, 1), max_value=datetime(9999, 12, 31, 23, 59, 59)),
            zone,
        ),
        "date": st.builds("{}{}".format, st.dates().map(lambda day: day.isoformat()), zone),
        "time": st.builds("{}{}".format, st.times().map(lambda moment: moment.isoformat()), zone),
        "duration": st.builds(
            "P{}DT{}H{}S".format, st.integers(0, 10**4), st.integers(0, 10**4), st.integers(0, 10**6)
        ),
        "yearMonthDuration": st.builds("P{}Y{}M".format, st.integers(0, 10**4), st.integers(0, 10**4)),
        "gYear": years.map("{:04d}".format),
        "gYearMonth": st.builds("{:04d}-{:02d}".format, years, months),
        "gMonth": months.map("--{:02d}".format),
        "gMonthDay": st.builds("--{:02d}-{:02d}".format, months, days),
        "gDay": days.map("---{:02d}".format),
        "base64Binary": st.binary(max_size=48).map(lambda value: b64encode(value).decode()),
    }
    return {f"{PREFIX}{name}": strategy for name, strategy in generators.items()}


@cache
def _lengths() -> dict[str, FormatLengths]:
    """Lengths of the generators for types that take length facets."""
    from hypothesis import strategies as st

    def text_of(start: str, rest: str) -> FormatLengths:
        def within(low: int, high: float) -> SearchStrategy[str]:
            most = "" if high == float("inf") else int(high) - 1
            return st.from_regex(f"[{start}][{rest}]{{{max(low - 1, 0)},{most}}}", fullmatch=True)

        return FormatLengths(shortest=1, longest=10**9, within=within)

    return {
        TOKEN: FormatLengths(shortest=0, longest=10**9, within=text_of("!-~", "!-~").within),
        NMTOKEN: text_of(f"{_NAME_REST}:", f"{_NAME_REST}:"),
        f"{PREFIX}Name": text_of(f"{_NAME_START}:", f"{_NAME_REST}:"),
        f"{PREFIX}NCName": text_of(_NAME_START, _NAME_REST),
        f"{PREFIX}anyURI": text_of("a-z", "a-z0-9/"),
        f"{PREFIX}language": FormatLengths(shortest=2, longest=5),
        f"{PREFIX}ID": FormatLengths(shortest=35, longest=35),
    }
