"""Values of string formats that fit a length range."""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache, partial
from string import ascii_lowercase, digits, hexdigits
from typing import TYPE_CHECKING

from hypothesis import strategies as st

from schemathesis.core import MAX_STRING_LENGTH
from schemathesis.core.file_samples import FILE_SAMPLES
from schemathesis.core.text import base64_text
from schemathesis.generation.jsonschema.sized_text import (
    Part,
    bytes_within,
    characters,
    fixed,
    one_of_texts,
    text_within,
    usual_lengths,
)
from schemathesis.specs.openapi.formats import (
    CSS21_COLOR_NAMES,
    FORMAT_LENGTHS,
    LABEL_CHARACTERS,
    LOCAL_PART_CHARACTERS,
    REGEX_ATOMS,
    REGEX_METACHARACTERS,
    REGEX_QUANTIFIERS,
    rfc3339_values,
)
from schemathesis.transport.serialization import Binary

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    LimitedValues = Callable[[int, float], SearchStrategy[str] | None]
    Shapes = list[list[Part]]

# RFC 1035, Section 2.3.4
_MAX_LABEL_LENGTH = 63
_MAX_DOMAIN_LENGTH = 253
# RFC 5321, Section 4.5.3.1
_MAX_LOCAL_PART_LENGTH = 64
_MAX_EMAIL_LENGTH = 255
# Lengths to use for formats whose generators have no upper limit of their own.
_USUAL_UNLIMITED_LENGTH = 48
_USUAL_FRACTION_DIGITS = 6
_USUAL_DURATION_DIGITS = 5
_TOP_LEVEL_DOMAINS = (
    one_of_texts(".com", ".org", ".net", ".dev"),
    one_of_texts(".io", ".de", ".fr", ".uk"),
    one_of_texts(".info", ".test"),
    one_of_texts(".example"),
)


def limited_formats(alphabet: SearchStrategy[str]) -> dict[str, LimitedValues]:
    """Generators that take a length range, by format name. They return `None` when no value has such a length."""
    generators: dict[str, LimitedValues] = {
        **_FORMATS,
        "regex": partial(_shaped, "regex", partial(_regexes, alphabet)),
        "json-pointer": partial(_shaped, "json-pointer", partial(_json_pointers, alphabet)),
        "relative-json-pointer": partial(_shaped, "relative-json-pointer", partial(_relative_json_pointers, alphabet)),
    }
    # Schemas repeat the same few limits.
    return {name: lru_cache(maxsize=128)(generator) for name, generator in generators.items()}


def _shaped(name: str, shapes: Callable[[int], Shapes], low: int, high: float) -> SearchStrategy[str] | None:
    """Values of the shapes that the format has for texts of up to a given length."""
    usual = min(FORMAT_LENGTHS[name][1], _USUAL_UNLIMITED_LENGTH)
    low, high = usual_lengths(low, high, usual)
    return text_within(shapes(high), low, high)


def _digits(usual: int, name: str, longest: int) -> int:
    """How many digits a number has at most: more than usual only when the text has to be longer than usual."""
    return usual if longest <= FORMAT_LENGTHS[name][1] else longest


def _fractions(name: str, longest: int) -> Shapes:
    return [[one_of_texts("."), characters(digits, 1, _digits(_USUAL_FRACTION_DIGITS, name, longest))]]


def _offsets(_: int) -> Shapes:
    return [[one_of_texts("Z")], [fixed(6, rfc3339_values("time-numoffset"))]]


def _partial_times(name: str, longest: int) -> Shapes:
    colon = one_of_texts(":")
    hour, minute, second = (fixed(2, rfc3339_values(f"time-{unit}")) for unit in ("hour", "minute", "second"))
    return [[hour, colon, minute, colon, second, *fraction] for fraction in ([], *_fractions(name, longest))]


def _full_times(name: str, longest: int) -> Shapes:
    return [[*time, *offset] for time in _partial_times(name, longest) for offset in _offsets(longest)]


def _date_times(longest: int) -> Shapes:
    date = fixed(10, rfc3339_values("full-date"))
    return [[date, one_of_texts("T"), *time] for time in _full_times("date-time", longest)]


def _durations(longest: int) -> Shapes:
    most_digits = _digits(_USUAL_DURATION_DIGITS, "duration", longest)
    number = [characters("123456789", 1, 1), characters(digits, 0, most_digits - 1)]
    years, months, days, hours, minutes, seconds = ([*number, one_of_texts(unit)] for unit in "YMDHMS")
    period, time = one_of_texts("P"), one_of_texts("T")
    return [
        [period, *number, one_of_texts("D", "W")],
        [period, time, *number, one_of_texts("H", "M", "S")],
        [period, *years, *months, *days],
        [period, time, *hours, *minutes, *seconds],
        [period, *days, time, *hours, *minutes, *seconds],
    ]


def _domains(name: str, longest: int) -> Shapes:
    label = characters(LABEL_CHARACTERS, 1, _MAX_LABEL_LENGTH)
    more = [one_of_texts("."), label]
    most_labels = 2 if longest <= FORMAT_LENGTHS[name][1] else _MAX_DOMAIN_LENGTH // _MAX_LABEL_LENGTH
    return [[label, *more * count, top_level] for count in range(most_labels) for top_level in _TOP_LEVEL_DOMAINS]


# "a.b". Real services reject one-letter top-level domains, so it is used only when nothing else is short enough.
_SHORTEST_DOMAIN = [characters(LABEL_CHARACTERS, 1, 1), one_of_texts("."), characters(ascii_lowercase, 1, 1)]


def _domains_within(name: str, low: int, high: float) -> SearchStrategy[str] | None:
    return _with_domain(name, _MAX_DOMAIN_LENGTH, [], [[]], low, high)


def _emails_within(name: str, low: int, high: float) -> SearchStrategy[str] | None:
    longest_local = 10 if low <= FORMAT_LENGTHS[name][1] else _MAX_LOCAL_PART_LENGTH
    local = characters(LOCAL_PART_CHARACTERS, 1, longest_local)
    return _with_domain(name, _MAX_EMAIL_LENGTH, [local, one_of_texts("@")], [[]], low, high)


def _uris_within(name: str, low: int, high: float) -> SearchStrategy[str] | None:
    path = [one_of_texts("/"), characters(LABEL_CHARACTERS, 0, MAX_STRING_LENGTH)]
    return _with_domain(name, MAX_STRING_LENGTH, [one_of_texts("https://")], [[], path], low, high)


def _uri_templates_within(low: int, high: float) -> SearchStrategy[str] | None:
    variable = one_of_texts("/{id}")
    path = [one_of_texts("/"), characters(LABEL_CHARACTERS, 1, MAX_STRING_LENGTH), variable]
    return _with_domain("uri-template", MAX_STRING_LENGTH, [one_of_texts("https://")], [[variable], path], low, high)


def _with_domain(
    name: str, longest: int, before: list[Part], after: Shapes, low: int, high: float
) -> SearchStrategy[str] | None:
    """Values with a domain name between other parts."""
    low, high = usual_lengths(low, min(high, longest), FORMAT_LENGTHS[name][1])
    values = text_within([[*before, *domain, *rest] for rest in after for domain in _domains(name, high)], low, high)
    if values is not None:
        return values
    return text_within([[*before, *_SHORTEST_DOMAIN, *rest] for rest in after], low, high)


@lru_cache
def _octet_of_length(length: int) -> SearchStrategy[str]:
    return st.integers(*{1: (0, 9), 2: (10, 99), 3: (100, 255)}[length]).map(str)


def _ipv4_addresses(_: int) -> Shapes:
    octet, dot = Part(1, 3, _octet_of_length), one_of_texts(".")
    return [[octet, dot, octet, dot, octet, dot, octet]]


def _ipv6_addresses(longest: int) -> Shapes:
    group = characters(hexdigits[:16], 1, 4)
    more = [one_of_texts(":"), group]
    # `::` stands for at least two groups of zeros.
    shortened = [[one_of_texts("::"), group, *more * count] for count in range(6)]
    mixed = [[group, *more * 5, one_of_texts(":"), *address] for address in _ipv4_addresses(longest)]
    return [[group, *more * 7], [one_of_texts("::")], *shortened, *mixed]


def _colors(_: int) -> Shapes:
    names = [[one_of_texts(name)] for name in CSS21_COLOR_NAMES]
    return [*([one_of_texts("#"), characters(hexdigits, length, length)] for length in (3, 6)), *names]


def _regexes(alphabet: SearchStrategy[str], longest: int) -> Shapes:
    literal = characters(_literals(alphabet), 0, longest)
    start, end = one_of_texts("", "^"), one_of_texts("", "$")
    return [[start, literal, end], [start, literal, one_of_texts(*REGEX_ATOMS), one_of_texts(*REGEX_QUANTIFIERS), end]]


@lru_cache
def _literals(alphabet: SearchStrategy[str]) -> SearchStrategy[str]:
    return alphabet.filter(lambda character: character not in REGEX_METACHARACTERS)


def _json_pointers(alphabet: SearchStrategy[str], longest: int) -> Shapes:
    token = [one_of_texts("/"), characters(_pointer_characters(alphabet), 0, longest)]
    return [[one_of_texts("")], token, [*token, *token], [*token, one_of_texts("~0", "~1"), *token]]


@lru_cache
def _pointer_characters(alphabet: SearchStrategy[str]) -> SearchStrategy[str]:
    return alphabet.filter(lambda character: character not in "~/")


def _relative_json_pointers(alphabet: SearchStrategy[str], longest: int) -> Shapes:
    # Levels to ascend have no leading zeros.
    levels = [[characters(digits, 1, 1)], [characters("123456789", 1, 1), characters(digits, 1, 4)]]
    targets = [[one_of_texts("#")], *_json_pointers(alphabet, longest)]
    return [[*level, *target] for level in levels for target in targets]


def _base64_within(low: int, high: float) -> SearchStrategy[str] | None:
    low, high = usual_lengths(low, high, _USUAL_UNLIMITED_LENGTH)
    # Three bytes make four characters.
    fewest, most = -(-low // 4), high // 4
    if fewest > most:
        return None
    return bytes_within(max(fewest * 3 - 2, 0), most * 3).map(base64_text)


def _binary_within(low: int, high: float) -> SearchStrategy[str]:
    samples = [sample for sample in FILE_SAMPLES.values() if low <= len(sample) <= high]
    arbitrary = bytes_within(*usual_lengths(low, high, _USUAL_UNLIMITED_LENGTH))
    return (st.sampled_from(samples) | arbitrary if samples else arbitrary).map(Binary)


_FORMATS: dict[str, LimitedValues] = {
    "time-secfrac": partial(_shaped, "time-secfrac", partial(_fractions, "time-secfrac")),
    "time-offset": partial(_shaped, "time-offset", _offsets),
    "partial-time": partial(_shaped, "partial-time", partial(_partial_times, "partial-time")),
    "full-time": partial(_shaped, "full-time", partial(_full_times, "full-time")),
    "time": partial(_shaped, "time", partial(_full_times, "time")),
    "date-time": partial(_shaped, "date-time", _date_times),
    "duration": partial(_shaped, "duration", _durations),
    "ipv4": partial(_shaped, "ipv4", _ipv4_addresses),
    "ipv6": partial(_shaped, "ipv6", _ipv6_addresses),
    "color": partial(_shaped, "color", _colors),
    **{name: partial(_domains_within, name) for name in ("hostname", "idn-hostname")},
    **{name: partial(_emails_within, name) for name in ("email", "idn-email")},
    **{name: partial(_uris_within, name) for name in ("uri", "uri-reference", "iri", "iri-reference")},
    "uri-template": _uri_templates_within,
    "binary": _binary_within,
    "byte": _base64_within,
}
