"""Generators for XML Schema built-in types that JSON Schema has no keyword for."""

from __future__ import annotations

import string
from base64 import b64encode
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING

import jsonschema_rs

from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.text import XML_FORBIDDEN_CHARACTERS
from schemathesis.generation.jsonschema.builder import build
from schemathesis.generation.jsonschema.context import Alphabet, FormatLengths
from schemathesis.specs.openapi.negative import negative_strategy
from schemathesis.specs.openapi.negative.mutations import compute_shortest_mutation_targets
from schemathesis.specs.soap.content import merge_groups

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.config import GenerationConfig
    from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue
    from schemathesis.generation.value import GeneratedValue

PREFIX = "xsd-"
TOKEN = f"{PREFIX}token"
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
    return build(
        schema,
        draft=jsonschema_rs.Draft202012,
        formats=_generators(characters.codec),
        format_lengths=_lengths(),
        alphabet=characters,
    ).map(merge_groups)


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
    return {f"{PREFIX}{name}": strategy for name, strategy in generators.items()}


@cache
def _lengths() -> dict[str, FormatLengths]:
    """Lengths of the generators for types that take length limits."""
    from hypothesis import strategies as st

    def text_of(first: str, rest: str, shortest: int) -> FormatLengths:
        def within(low: int, high: float) -> SearchStrategy[str]:
            most = "" if high == float("inf") else int(high) - 1
            return st.from_regex(f"[{first}][{rest}]{{{max(low - 1, 0)},{most}}}", fullmatch=True)

        return FormatLengths(shortest=shortest, longest=10**9, within=within)

    return {TOKEN: text_of("!-~", "!-~", 0), f"{PREFIX}anyURI": text_of("a-z", "a-z0-9/", 1)}
