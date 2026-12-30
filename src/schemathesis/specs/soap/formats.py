"""Generators for XML Schema built-in types that JSON Schema has no keyword for."""

from __future__ import annotations

import re
import string
from base64 import b64encode
from dataclasses import replace
from datetime import datetime
from functools import cache
from typing import TYPE_CHECKING

import jsonschema_rs

from schemathesis.core.jsonschema.patterns import shorten_long_repeats, update_quantifier
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.text import XML_FORBIDDEN_CHARACTERS
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY, build
from schemathesis.generation.jsonschema.context import Alphabet, FormatLengths
from schemathesis.specs.openapi.negative import negative_strategy
from schemathesis.specs.openapi.negative.mutations import compute_shortest_mutation_targets
from schemathesis.specs.soap.content import merge_groups
from schemathesis.specs.soap.rare_values import RarelyFrom

if TYPE_CHECKING:
    from collections.abc import Container

    from hypothesis.strategies import SearchStrategy

    from schemathesis.config import GenerationConfig
    from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue
    from schemathesis.generation.value import GeneratedValue

PREFIX = "xsd-"
TOKEN = f"{PREFIX}token"
# Floating-point values that JSON has no numbers for.
NOT_FINITE = f"{PREFIX}not-finite"
_NAME_START = "A-Za-z_"
_NAME_REST = r"A-Za-z0-9._\-"
# What values of the types are, for schemas that restrict them further.
_NCNAME = f"^[{_NAME_START}][{_NAME_REST}]*$"
LEXICAL_PATTERNS = {
    "language": "^[a-zA-Z]{1,8}(?:-[a-zA-Z0-9]{1,8})*$",
    "NMTOKEN": f"^[{_NAME_REST}:]+$",
    "Name": f"^[{_NAME_START}:][{_NAME_REST}:]*$",
    "NCName": _NCNAME,
    "QName": _NCNAME,
}
# Whitespace-separated names, where a name has any character except the ASCII ones that no receiver accepts in it.
_ANY_NAME = r"[^\x00-@\[-^`{-\x7F][^\x00-,/:-@\[-^`{-\x7F]*"
NAMES = rf"^[ \t\r\n]*{_ANY_NAME}(?:[ \t\r\n]+{_ANY_NAME})*[ \t\r\n]*$"
# Formats whose generated values are always names, like `en-US` or `P1D`.
FORMATS_OF_NAMES = frozenset(
    f"{PREFIX}{name}"
    for name in ("language", "NCName", "QName", "ID", "duration", "dayTimeDuration", "yearMonthDuration")
)
_MAX_DURATION = (10**4, 10**4, 10**6)
# The shortest and the longest generated duration.
DURATION_LIMITS = tuple("P{}DT{}H{}S".format(*parts) for parts in ((0, 0, 0), _MAX_DURATION))


def name_for(builtin: str) -> str | None:
    """Format name for a built-in type, if there is a generator for it."""
    name = f"{PREFIX}{builtin}"
    return name if name in _generators("utf-8") else None


def alphabet(*, allow_x00: bool = True, codec: str | None = "utf-8") -> Alphabet:
    return Alphabet(allow_x00=allow_x00, codec=codec or "utf-8", exclude_characters=XML_FORBIDDEN_CHARACTERS)


def message_values(schema: JsonSchema, characters: Alphabet) -> SearchStrategy[JsonValue]:
    """Values a message schema allows, with strings XML can carry."""
    usual = _values(schema, characters, _generators(characters.codec))
    rare_forms = _rare_forms()
    if usual is EMPTY_STRATEGY or not _has_format(schema, rare_forms):
        return usual
    rare = _values(schema, characters, _generators_with_rare_forms(characters.codec))
    return RarelyFrom(rare, usual)


def _values(
    schema: JsonSchema, characters: Alphabet, generators: dict[str, SearchStrategy[str]]
) -> SearchStrategy[JsonValue]:
    return build(
        schema,
        draft=jsonschema_rs.Draft202012,
        formats=generators,
        format_lengths=_lengths(),
        alphabet=characters,
    ).map(merge_groups)


def _has_format(node: object, names: Container[str]) -> bool:
    if isinstance(node, dict):
        # A property can have this name.
        name = node.get("format")
        return (isinstance(name, str) and name in names) or any(_has_format(child, names) for child in node.values())
    return isinstance(node, list) and any(_has_format(child, names) for child in node)


def invalid_message_values(
    schema: JsonSchemaObject, locations: dict[str, str], label: str, characters: Alphabet, generation: GenerationConfig
) -> SearchStrategy[GeneratedValue]:
    """Values a bundled message schema does not allow. Written as XML, some of them are still valid."""
    return negative_strategy(
        schema,
        label,
        ParameterLocation.BODY,
        # XML media types stand for the way Open API maps values to XML.
        None,
        generation,
        custom_formats=_generators(characters.codec),
        validator_cls=jsonschema_rs.Draft202012Validator,
        name_to_uri=locations,
        target_descriptors=compute_shortest_mutation_targets(schema),
        alphabet=replace(characters, min_name_length=1, name_characters=string.ascii_letters),
        format_lengths=_lengths(),
    ).map(lambda generated: generated.map_value(merge_groups))


@cache
def _generators(codec: str | None) -> dict[str, SearchStrategy[str]]:
    from hypothesis import strategies as st

    characters = st.characters(codec=codec, min_codepoint=33, max_codepoint=0x24F, exclude_categories=["Cc", "Z"])
    word = st.text(characters, min_size=1)
    # A receiver removes other whitespace from values of these types.
    token = st.lists(word, max_size=3).map(" ".join)
    unqualified_name = st.from_regex(f"[{_NAME_START}][{_NAME_REST}]*", fullmatch=True)
    required_zone = st.sampled_from(["Z", "+02:00", "-05:30"])
    zone = st.just("") | required_zone
    moments = st.datetimes().map(lambda moment: moment.isoformat())
    duration = st.builds("P{}DT{}H{}S".format, *(st.integers(0, most) for most in _MAX_DURATION))
    years = st.integers(1, 9999)
    months = st.integers(1, 12)
    # Days every month has.
    days = st.integers(1, 28)
    generators = {
        "token": token,
        "anySimpleType": token,
        "anyAtomicType": token,
        "language": st.sampled_from(["en", "en-US", "de-AT", "fr"]),
        "NMTOKEN": st.from_regex(f"[{_NAME_REST}:]+", fullmatch=True),
        "Name": st.from_regex(f"[{_NAME_START}:][{_NAME_REST}:]*", fullmatch=True),
        "NCName": unqualified_name,
        "QName": unqualified_name,
        # Unique within a message.
        "ID": st.uuids().map(lambda value: f"id-{value.hex}"),
        "anyURI": st.from_regex(r"https://[a-z]{1,10}\.example/[a-z0-9]{0,10}", fullmatch=True),
        "dateTime": st.builds("{}{}".format, moments, zone),
        "dateTimeStamp": st.builds("{}{}".format, moments, required_zone),
        "date": st.builds("{}{}".format, st.dates().map(lambda day: day.isoformat()), zone),
        "time": st.builds("{}{}".format, st.times().map(lambda moment: moment.isoformat()), zone),
        "duration": duration,
        "dayTimeDuration": duration,
        "yearMonthDuration": st.builds("P{}Y{}M".format, st.integers(0, 10**4), st.integers(0, 10**4)),
        "gYear": years.map("{:04d}".format),
        "gYearMonth": st.builds("{:04d}-{:02d}".format, years, months),
        "gMonth": months.map("--{:02d}".format),
        "gMonthDay": st.builds("--{:02d}-{:02d}".format, months, days),
        "gDay": days.map("---{:02d}".format),
        "base64Binary": st.binary(max_size=48).map(lambda value: b64encode(value).decode()),
        "hexBinary": st.binary(max_size=48).map(lambda value: value.hex().upper()),
    }
    # Only messages with rare forms have these values.
    return {NOT_FINITE: st.nothing(), **{f"{PREFIX}{name}": strategy for name, strategy in generators.items()}}


@cache
def _generators_with_rare_forms(codec: str | None) -> dict[str, SearchStrategy[str]]:
    return {**_generators(codec), **_rare_forms()}


@cache
def _rare_forms() -> dict[str, SearchStrategy[str]]:
    """Valid forms of values that services often do not expect, by the format of the type."""
    from hypothesis import strategies as st

    # The end of the last day is in a year with five digits.
    moments = st.datetimes(max_value=datetime(9999, 12, 30))

    def forms(*templates: str) -> SearchStrategy[str]:
        return st.builds(_format_moment, st.sampled_from(templates), moments)

    # `+14:00` is the largest offset there is.
    return {
        NOT_FINITE: st.sampled_from(["INF", "-INF", "NaN"]),
        f"{PREFIX}dateTime": forms("{day}T24:00:00", "{day}T{time}+14:00"),
        f"{PREFIX}time": forms("24:00:00", "{time}+14:00"),
        f"{PREFIX}date": forms("{day}+14:00"),
    }


def _format_moment(template: str, moment: datetime) -> str:
    return template.format(day=moment.date().isoformat(), time=moment.time().isoformat())


@cache
def _lengths() -> dict[str, FormatLengths]:
    """Lengths of the generators for types that take length limits."""
    from hypothesis import strategies as st

    def text_of(first: str, rest: str, shortest: int) -> FormatLengths:
        def within(low: int, high: float) -> SearchStrategy[str]:
            longest = None if high == float("inf") else int(high)
            pattern = update_quantifier(f"^[{first}][{rest}]*$", max(low, 1), longest)
            shortened = shorten_long_repeats(re.compile(pattern))
            return st.from_regex(shortened.compiled, fullmatch=True).map(shortened.lengthen)

        return FormatLengths(shortest=shortest, longest=10**9, within=within)

    return {TOKEN: text_of("!-~", "!-~", 0), f"{PREFIX}anyURI": text_of("a-z", "a-z0-9/", 1)}
