from __future__ import annotations

import re
import re._constants as sre
import re._parser as sre_parse
import string
import sys
import unicodedata
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, NamedTuple, TypeAlias

from schemathesis.core import INTERNAL_BUFFER_SIZE, MAX_STRING_LENGTH
from schemathesis.core.errors import InternalError
from schemathesis.core.jsonschema import pattern_matcher

# Python approximations of PCRE/Java/JS Unicode property escapes, covering Latin-based scripts
_LETTER_CLASS = r"a-zA-Z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u024F"
# Cases alternate between neighbours past Latin-1, so no range covers one of them.
_LETTER_UPPER_CLASS, _LETTER_LOWER_CLASS = (
    "".join(rf"\u{code:04X}" for code in range(0x250) if unicodedata.category(chr(code)) == category)
    for category in ("Lu", "Ll")
)
_OTHER_LETTER_CLASS = r"\u00AA\u00BA\u01BB\u01C0-\u01C3\u0294"
_DIGIT_CLASS = r"0-9"
_ALNUM_CLASS = rf"{_LETTER_CLASS}{_DIGIT_CLASS}"
_SPACE_CLASS = r" \t\n\r\f\v"
_SEPARATOR_CLASS = r" \u00A0\u2000-\u200A\u202F\u205F\u3000"
_XDIGIT_CLASS = r"0-9A-Fa-f"
_ASCII_CLASS = r"\x00-\x7F"
# Punctuation: ASCII + Latin-1 Supplement + General Punctuation
_PUNCT_CLASS = r"!\"#%&'()*,\-./:;?@\[\\\]_{}\u00A1\u00A7\u00AB\u00B6\u00B7\u00BB\u00BF\u2010-\u2027\u2030-\u203E"
# Combining marks (common diacritical marks)
_MARK_CLASS = r"\u0300-\u036F\u0483-\u0489\u1DC0-\u1DFF\u20D0-\u20F0"
# Symbols: currency, math, misc symbols
_SYMBOL_CLASS = r"$+<=>^`|~\u00A2-\u00A6\u00A8\u00A9\u00AC\u00AE-\u00B1\u00B4\u00D7\u00F7\u2200-\u22FF\u2600-\u26FF"
# Control characters
_CONTROL_CLASS = r"\x00-\x1F\x7F-\x9F"
# Graph (visible characters) and Print (graph + space)
_GRAPH_CLASS = r"!-~\u00A1-\u00AC\u00AE-\u00FF"
_PRINT_CLASS = rf" {_GRAPH_CLASS}"
# Blank (horizontal whitespace)
_BLANK_CLASS = r" \t"
# Scripts, kept to the blocks the validating engine agrees are part of them
_HAN_CLASS = (
    r"\u2E80-\u2E99\u2E9B-\u2EF3\u2F00-\u2FD5\u3005\u3007\u3021-\u3029\u3038-\u303B"
    r"\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFA6D\uFA70-\uFAD9"
)
_GREEK_CLASS = (
    r"\u0370-\u0373\u0375-\u0377\u037A-\u037D\u0384\u0386\u0388-\u038A\u038C\u038E-\u03A1"
    r"\u03A3-\u03E1\u03F0-\u03FF\u1F00-\u1F15\u1F18-\u1F1D\u1F20-\u1F45"
)
_CYRILLIC_CLASS = r"\u0400-\u0481\u048A-\u052F\u1C80-\u1C88\u2DE0-\u2DFF\uA640-\uA69F"
_HIRAGANA_CLASS = r"\u3041-\u3096\u309D-\u309F"
_KATAKANA_CLASS = r"\u30A1-\u30FA\u30FD-\u30FF\u31F0-\u31FF\uFF66-\uFF6F\uFF71-\uFF9D"
_HANGUL_CLASS = (
    r"\u1100-\u11FF\u3131-\u318E\uA960-\uA97C\uAC00-\uD7A3\uD7B0-\uD7C6\uD7CB-\uD7FB"
    r"\uFFA0-\uFFBE\uFFC2-\uFFC7\uFFCA-\uFFCF\uFFD2-\uFFD7\uFFDA-\uFFDC"
)

# Raw class contents (no surrounding brackets) used when `\p{X}` is nested inside a character class.
_UNICODE_PROPERTY_RAW_MAP: dict[str, str] = {
    "L": _LETTER_CLASS,
    "Lu": _LETTER_UPPER_CLASS,
    "Ll": _LETTER_LOWER_CLASS,
    "Lo": _OTHER_LETTER_CLASS,
    "N": _DIGIT_CLASS,
    "Nd": _DIGIT_CLASS,
    "Alpha": _LETTER_CLASS,
    "Digit": _DIGIT_CLASS,
    "XDigit": _XDIGIT_CLASS,
    "Alnum": _ALNUM_CLASS,
    "Space": _SPACE_CLASS,
    "Z": _SEPARATOR_CLASS,
    "Zs": _SEPARATOR_CLASS,
    "P": _PUNCT_CLASS,
    "Punct": _PUNCT_CLASS,
    "M": _MARK_CLASS,
    "S": _SYMBOL_CLASS,
    "C": _CONTROL_CLASS,
    "Cc": _CONTROL_CLASS,
    "Cntrl": _CONTROL_CLASS,
    "ASCII": _ASCII_CLASS,
    "Graph": _GRAPH_CLASS,
    "Print": _PRINT_CLASS,
    "Blank": _BLANK_CLASS,
    "Upper": _LETTER_UPPER_CLASS,
    "IsLetter": _LETTER_CLASS,
    "Greek": _GREEK_CLASS,
    "Cyrillic": _CYRILLIC_CLASS,
    "Han": _HAN_CLASS,
    "Hiragana": _HIRAGANA_CLASS,
    "Katakana": _KATAKANA_CLASS,
    "Hangul": _HANGUL_CLASS,
}
# Script classes are the blocks the validating engine agrees are part of a script, not the whole of
# it, so negating one would accept characters that still belong to the script.
_PARTIAL_SCRIPT_CLASSES = frozenset({"Greek", "Cyrillic", "Han", "Hiragana", "Katakana", "Hangul"})
# Single-letter shorthand (`\pL`, `\pN`, ...) raw equivalents.
_UNICODE_SHORTHAND_RAW_MAP = {name: _UNICODE_PROPERTY_RAW_MAP[name] for name in "LNPMSCZ"}
_UNICODE_SHORTHAND_MAP = (
    *((rf"\p{name}", f"[{raw}]") for name, raw in _UNICODE_SHORTHAND_RAW_MAP.items()),
    *((rf"\P{name}", f"[^{_UNICODE_PROPERTY_RAW_MAP[name]}]") for name in "LNCM"),
)
# Escapes standing on their own; the ones inside a class are inlined before these run.
_UNICODE_PROPERTY_MAP = (
    *((rf"\p{{{name}}}", f"[{raw}]") for name, raw in _UNICODE_PROPERTY_RAW_MAP.items()),
    *((rf"\P{{{name}}}", f"[^{_UNICODE_PROPERTY_RAW_MAP[name]}]") for name in ("L", "N", "Nd", "C", "Cc", "M")),
    *_UNICODE_SHORTHAND_MAP,
)

# POSIX classes, valid only inside `[...]` in PCRE; Python's `re` misparses them with a FutureWarning.
_POSIX_CLASS_RAW_MAP: dict[str, str] = {
    "alpha": _LETTER_CLASS,
    "alnum": _ALNUM_CLASS,
    "digit": _DIGIT_CLASS,
    "upper": _LETTER_UPPER_CLASS,
    "lower": _LETTER_LOWER_CLASS,
    "space": _SPACE_CLASS,
    "xdigit": _XDIGIT_CLASS,
    "print": _PRINT_CLASS,
    "graph": _GRAPH_CLASS,
    "punct": _PUNCT_CLASS,
    "cntrl": _CONTROL_CLASS,
    "blank": _BLANK_CLASS,
    "ascii": _ASCII_CLASS,
}

_MAX_CODEPOINT = sys.maxunicode
_SURROGATES = (0xD800, 0xDFFF)

_Interval: TypeAlias = tuple[int, int]


def _merged_intervals(intervals: list[_Interval]) -> list[_Interval]:
    out: list[_Interval] = []
    for low, high in sorted(intervals):
        if out and low <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], high))
        else:
            out.append((low, high))
    return out


def _negated_intervals(intervals: list[_Interval]) -> list[_Interval]:
    # Surrogates join the set being negated, so no gap can contain one: no JSON string holds them,
    # and Hypothesis rejects them as literals.
    out: list[_Interval] = []
    cursor = 0
    for low, high in _merged_intervals([*intervals, _SURROGATES]):
        if low > cursor:
            out.append((cursor, low - 1))
        cursor = max(cursor, high + 1)
    if cursor <= _MAX_CODEPOINT:
        out.append((cursor, _MAX_CODEPOINT))
    return out


def _serialize_intervals(intervals: list[_Interval]) -> str:
    return "".join(_serialize_range(low, high) for low, high in _merged_intervals(intervals))


def _negated_class(raw: str) -> str:
    """Raw class contents accepting every codepoint `raw` rejects."""
    parsed = _parse_regex(f"[{raw}]")
    assert parsed is not None, raw
    # Every class this is called with is written as several literals and ranges, so it reads back as one set of them.
    ((_, members),) = parsed
    return _serialize_intervals(
        _negated_intervals([(value, value) if op == LITERAL else value for op, value in members])
    )


def _serialize_range(low: int, high: int) -> str:
    if low == high:
        return _serialize_literal_in_class(low)
    return f"{_serialize_literal_in_class(low)}-{_serialize_literal_in_class(high)}"


_BRACE_HEX_DIGITS = re.compile(r"[0-9A-Fa-f]{1,6}\Z")
_CLASS_ESCAPES = frozenset({r"\d", r"\D", r"\w", r"\W", r"\s", r"\S"})


def _inline_unicode_in_classes(pattern: str) -> str | None:
    r"""Inline `\p{X}` and `\P{X}` contents inside `[...]` and escape ECMA class literals for Python."""
    out: list[str] = []
    i = 0
    in_class = False
    # Length of `out` once the atom closing a range around a class escape is written; a hyphen right after it is literal.
    range_end = -1
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            next_ch = pattern[i + 1]
            # `[^contents]` cannot combine with sibling class members, so the negated class is written out.
            if in_class and next_ch == "P" and i + 2 < n and pattern[i + 2] == "{":
                end = pattern.find("}", i + 3)
                name = pattern[i + 3 : end] if end != -1 else ""
                raw = None if name in _PARTIAL_SCRIPT_CLASSES else _UNICODE_PROPERTY_RAW_MAP.get(name)
                # An unknown name, or one standing for part of a script, cannot be negated.
                if raw is None:
                    return None
                out.append(_negated_class(raw))
                i = end + 1
                continue
            if in_class and next_ch == "P":
                return None
            if in_class and next_ch == "p" and i + 2 < n:
                if pattern[i + 2] == "{":
                    end = pattern.find("}", i + 3)
                    if end != -1:
                        name = pattern[i + 3 : end]
                        raw = _UNICODE_PROPERTY_RAW_MAP.get(name)
                        if raw is not None:
                            out.append(raw)
                            i = end + 1
                            continue
                else:
                    raw = _UNICODE_SHORTHAND_RAW_MAP.get(pattern[i + 2])
                    if raw is not None:
                        out.append(raw)
                        i += 3
                        continue
            # `\x{...}` is how PCRE writes a codepoint; Python wants a fixed-width escape.
            if next_ch == "x" and pattern[i + 2 : i + 3] == "{":
                end = pattern.find("}", i + 3)
                digits = pattern[i + 3 : end] if end != -1 else ""
                if not _BRACE_HEX_DIGITS.match(digits):
                    return None
                code = int(digits, 16)
                if code > _MAX_CODEPOINT:
                    return None
                out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
                i = end + 1
                continue
            # Other escapes (`\[`, `\]`, `\\`, unknown `\p{Greek}`) pass through unchanged, each as one atom.
            width = 4 if next_ch == "x" else 6 if next_ch == "u" else 2
            out.append(pattern[i : i + width])
            i += width
            continue
        # These doubled characters are literals in ECMA classes, but Python warns that they may
        # become set operators. Escaping each member preserves the class while keeping compilation quiet.
        if in_class and ch in "&~|" and pattern[i + 1 : i + 2] == ch:
            while i < n and pattern[i] == ch:
                out.append(f"\\{ch}")
                i += 1
            continue
        # POSIX character class `[:name:]` nested inside `[...]`: ECMA reads it literally, but authors mean the class.
        if in_class and ch == "[" and i + 1 < n and pattern[i + 1] == ":":
            end = pattern.find(":]", i + 2)
            if end != -1:
                inner = pattern[i + 2 : end]
                # Negated POSIX class `[:^X:]` cannot compose with sibling class members.
                if inner.startswith("^"):
                    return None
                raw = _POSIX_CLASS_RAW_MAP.get(inner)
                if raw is None:
                    # Unknown POSIX name, or not a POSIX class at all
                    return None
                out.append(raw)
                i = end + 2
                continue
        # ECMA reads a hyphen beside a class escape like `\w` as a literal, while Python refuses the range.
        if (
            in_class
            and ch == "-"
            and pattern[i + 1 : i + 2] != "]"
            and (
                (out and out[-1] in _CLASS_ESCAPES) or len(out) == range_end or pattern[i + 1 : i + 3] in _CLASS_ESCAPES
            )
        ):
            if len(out) != range_end:
                range_end = len(out) + 2
            out.append(r"\-")
            i += 1
            continue
        if in_class and ch == "[":
            out.append(r"\[")
            i += 1
            continue
        if ch == "]" and not in_class:
            out.append(r"\]")
            i += 1
            continue
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_group_names(pattern: str) -> str:
    """Named groups as plain ones, leaving lookbehind and literal text alone."""
    # Some engine rejects each way of writing a group name, and names constrain nothing, so dropping them is safe.
    out: list[str] = []
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
        elif ch == "[":
            in_class = True
        elif ch == "(":
            name_start = -1
            if pattern.startswith("(?P<", i):
                name_start = i + 4
            # `(?<=` and `(?<!` open a lookbehind, which defines no group.
            elif pattern.startswith("(?<", i) and pattern[i + 3 : i + 4] not in ("=", "!"):
                name_start = i + 3
            if name_start != -1:
                end = pattern.find(">", name_start)
                if end != -1:
                    out.append("(")
                    i = end + 1
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


@lru_cache(maxsize=256)
def normalize_regex(pattern: object) -> str | None:
    r"""Translate `\p{L}` / `\pL`, `\x{..}`, POSIX classes, ECMA class literals, `\A` / `\Z` and named groups.

    `None` when nothing needs translating, translation fails, or the result is not a valid Python regex.
    """
    if not isinstance(pattern, str):
        return None
    stripped = _strip_group_names(pattern)
    has_named_group = stripped != pattern
    translated = _inline_unicode_in_classes(stripped)
    if translated is None:
        return None
    has_class_literals = translated != stripped
    has_braced = r"\p{" in pattern or r"\P{" in pattern
    has_shorthand = any(escape in pattern for escape, _ in _UNICODE_SHORTHAND_MAP)
    # PCRE brace hex escapes are not read by Python `re`.
    has_brace_hex = r"\x{" in pattern
    has_python_anchors = pattern.startswith(r"\A") or pattern.endswith(r"\Z")

    if not any((has_braced, has_shorthand, has_class_literals, has_python_anchors, has_brace_hex, has_named_group)):
        return None

    for pcre_escape, python_equiv in _UNICODE_PROPERTY_MAP:
        translated = translated.replace(pcre_escape, python_equiv)

    # Escapes left untranslated are unsupported
    if r"\p{" in translated or r"\P{" in translated:
        return None

    # Rust equivalents of Python-specific anchors
    if translated.startswith(r"\A"):
        translated = "^" + translated[2:]
    if translated.endswith(r"\Z"):
        translated = translated[:-2] + "$"

    if is_valid_python_regex(translated):
        return translated
    return None


_POSIX_NAME_RE = re.compile(r"\[:\^?[a-zA-Z]+:\]")
_POSIX_CLASS_RE = re.compile(r"\[\[:\^?[a-zA-Z]+:\]")


def is_valid_jsonschema_rs_regex(pattern: str) -> bool:
    """Whether the engine behind validation and canonicalization can compile the pattern."""
    return pattern_matcher(pattern) is not None


def enforced_pattern(pattern: object) -> str | None:
    """The pattern a schema keeps, or `None` when the validator cannot compile it and it is dropped."""
    # Python's stand-in for a Unicode property is approximate, so the validator reads the property itself. POSIX classes
    # still need the translation: the validator takes them for literal characters.
    if (
        isinstance(pattern, str)
        and (r"\p" in pattern or r"\P" in pattern)
        and _POSIX_NAME_RE.search(pattern) is None
        and is_valid_jsonschema_rs_regex(pattern)
    ):
        return pattern
    translated = normalize_regex(pattern)
    current = translated if translated is not None else pattern
    if not isinstance(current, str) or not is_valid_jsonschema_rs_regex(current):
        return None
    return current


def is_valid_python_regex(pattern: str) -> bool:
    # Python's `re` reads a nested `[:alnum:]` as literal characters; report it invalid so callers translate it first.
    if _POSIX_CLASS_RE.search(pattern):
        return False
    try:
        # Only whether it compiles matters; CPython warns about some bracket shapes it will parse differently.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            re.compile(pattern)
        return True
    except re.error:
        return False


@lru_cache(maxsize=256)
def python_pattern(pattern: object) -> str | None:
    """`pattern` in a form Python `re` compiles, or `None`. Approximate, so check drawn values against the original."""
    if not isinstance(pattern, str):
        return None
    return pattern if is_valid_python_regex(pattern) else normalize_regex(pattern)


_LAST_LATIN_CODEPOINT = 0x24F
# Categories holding the members of a property its class above leaves out, for names that are not categories themselves.
_PROPERTY_CATEGORIES: dict[str, tuple[str, ...]] = {
    "Alpha": ("L", "M", "Nl", "So"),
    "Alnum": ("L", "M", "N", "So"),
    "Digit": ("Nd",),
    "Upper": ("Lu", "Nl", "So"),
    "IsLetter": ("L",),
    "Space": ("Cc", "Z"),
    "Blank": ("Zs",),
    "Graph": ("Cf", "Co", "L", "M", "N", "P", "S"),
    "Print": ("Cf", "Co", "L", "M", "N", "P", "S", "Zs"),
    "Punct": ("P",),
    "Greek": ("L", "M", "N", "S"),
    "Cyrillic": ("L", "M"),
    "Han": ("Lo", "Lm", "Nl"),
    "Hiragana": ("L", "So"),
    "Katakana": ("L", "So"),
    "Hangul": ("Lo", "M", "So"),
}
_NEGATED_CLASS_OR_PROPERTY = re.compile(r"\[\^(?:\\.|[^\]\\])*\]|\\P(?:\{\w+\}|\w)")
_PROPERTY_NAME = re.compile(r"\\[pP](?:\{(\w+)\}|(\w))")


class NegatedProperties(NamedTuple):
    """Characters to keep out of a string so a negated Unicode property never lets a member through."""

    categories: tuple[str, ...]
    # Latin characters stay drawable whatever their category, as the property classes list them.
    latin: str


@lru_cache(maxsize=256)
def negated_properties(pattern: str) -> NegatedProperties | None:
    r"""What to avoid when drawing for `[^\p{L}]` or `\P{L}`, whose class lists only some letters."""
    names = {
        braced or shorthand
        for negated in _NEGATED_CLASS_OR_PROPERTY.findall(pattern)
        for braced, shorthand in _PROPERTY_NAME.findall(negated)
    }
    # The validator may know a newer Unicode version, where an unassigned character belongs to the property.
    categories = {"Cn"}
    unlisted: set[str] = set()
    for name in names & _UNICODE_PROPERTY_RAW_MAP.keys():
        found = _PROPERTY_CATEGORIES.get(name) or ((name,) if len(name) <= 2 else ())
        categories.update(found)
        listed = re.compile(f"[{_UNICODE_PROPERTY_RAW_MAP[name]}]")
        unlisted.update(
            char
            for char in map(chr, range(_LAST_LATIN_CODEPOINT + 1))
            if unicodedata.category(char).startswith(found) and not listed.match(char)
        )
    if categories == {"Cn"}:
        return None
    latin = "".join(char for char in map(chr, range(_LAST_LATIN_CODEPOINT + 1)) if char not in unlisted)
    return NegatedProperties(tuple(sorted(categories)), latin)


REPEATS = (sre.MIN_REPEAT, sre.MAX_REPEAT, sre.POSSESSIVE_REPEAT)
LITERAL = sre.LITERAL
NOT_LITERAL = sre.NOT_LITERAL
IN = sre.IN
MAXREPEAT = sre_parse.MAXREPEAT

# sre_parse AST node `(opcode, value)`; `value` depends on the opcode, a tagged union Python types cannot express.
_Node: TypeAlias = tuple[int, Any]

# Specific value shapes for opcodes that hold structured data
_RepeatValue: TypeAlias = tuple[int, int, list[_Node]]
_SubpatternValue: TypeAlias = tuple[int | str | None, int, int, list[_Node]]
_BranchValue: TypeAlias = tuple[None, list[list[_Node]]]


def compile_ecma_pattern(pattern: str) -> re.Pattern[str] | None:
    """The pattern under the validator's reading of it, or `None` when Python `re` rejects it."""
    # `re.ASCII`: the validator's engine expands `\d`, `\w` and `\b` over ASCII, Python over the whole
    # of Unicode, so the default reading draws values the schema rejects. `\s` follows neither reading.
    try:
        return re.compile(anchor_end_of_string(_rewrite_empty_classes(pattern)), re.ASCII)
    except (re.error, ValueError):
        return None


def _rewrite_empty_classes(pattern: str) -> str:
    """`pattern` with ECMA `[]`, which matches no character, and `[^]`, which matches any, written for Python."""
    # Python reads a `]` right after `[` or `[^` as a member of the class.
    if "[]" not in pattern and "[^]" not in pattern:
        return pattern
    out: list[str] = []
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif pattern.startswith("[]", i):
            out.append(r"[^\s\S]")
            i += 2
            continue
        elif pattern.startswith("[^]", i):
            out.append(r"[\s\S]")
            i += 3
            continue
        elif ch == "[":
            in_class = True
        out.append(ch)
        i += 1
    return "".join(out)


@lru_cache(maxsize=256)
def anchor_end_of_string(pattern: str) -> str:
    r"""`pattern` with its closing `$` written as `\Z`, the end of the string the validator means."""
    # Python's `$` also matches before a final newline, which only a closing `$` lets a drawn value contain.
    try:
        parsed = sre_parse.parse(pattern)
    except (re.error, InternalError):
        return pattern
    if (
        parsed
        and parsed[-1] == (sre.AT, sre.AT_END)
        and not parsed.state.flags & re.MULTILINE
        and pattern.endswith("$")
    ):
        return pattern[:-1] + r"\Z"
    return pattern


@lru_cache(maxsize=256)
def _parse_regex(pattern: str) -> list[_Node] | None:
    """Parse `pattern` to an sre AST node list (None if invalid); the cached result must not be mutated."""
    try:
        return list(sre_parse.parse(pattern))
    except (re.error, InternalError):
        return None


def _nodes_guarantee(nodes: list[_Node], forces: Callable[[int, Any], bool]) -> bool:
    """True if every match of `nodes` contains a char that `forces` flags; `forces` sees only leaf nodes."""
    for op, value in nodes:
        if op == sre.SUBPATTERN:
            _, _, _, inner = value
            if _nodes_guarantee(list(inner), forces):
                return True
        elif op in REPEATS:
            min_repeat, _, inner = value
            if min_repeat >= 1 and _nodes_guarantee(list(inner), forces):
                return True
        elif op == sre.BRANCH:
            _, alternatives = value
            if all(_nodes_guarantee(list(alt), forces) for alt in alternatives):
                return True
        elif forces(op, value):
            return True
    return False


@lru_cache
def pattern_length_bounds(pattern: str) -> tuple[int, int | None]:
    """Min and max length of strings the pattern matches; max is `None` when unbounded."""
    parsed = _parse_regex(pattern)
    if parsed is None:
        return (0, None)
    min_length = _shortest_match_length(parsed)
    max_length = _longest_match_length(parsed)
    return (min_length, None if max_length == MAXREPEAT else max_length)


# Anchors, lookaround and back-references make a match depend on where in the string it is tried,
# so an empty match at position 0 is no longer guaranteed.
_POSITION_DEPENDENT_OPS = frozenset({sre.AT, sre.ASSERT, sre.ASSERT_NOT, sre.GROUPREF, sre.GROUPREF_EXISTS})


def _is_position_dependent(nodes: list[_Node]) -> bool:
    for op, value in nodes:
        if op in _POSITION_DEPENDENT_OPS:
            return True
        if op == sre.SUBPATTERN:
            if _is_position_dependent(list(value[3])):
                return True
        elif op in REPEATS:
            if _is_position_dependent(list(value[2])):
                return True
        elif op == sre.BRANCH and any(_is_position_dependent(list(alternative)) for alternative in value[1]):
            return True
    return False


@lru_cache
def matches_every_string(pattern: str) -> bool:
    """True if every string contains a match, so no value can violate `pattern`; unknown constructs return False."""
    parsed = _parse_regex(pattern)
    if parsed is None or _is_position_dependent(parsed):
        return False
    return all(op in REPEATS and value[0] == 0 for op, value in parsed)


@lru_cache
def pattern_requires_literal(pattern: str, chars: str) -> bool:
    """True if every match of `pattern` contains a char from `chars`."""
    parsed = _parse_regex(pattern)
    if parsed is None:
        return False
    charcodes = frozenset(ord(ch) for ch in chars)
    return _nodes_guarantee(parsed, lambda op, value: op == LITERAL and value in charcodes)


@lru_cache
def pattern_requires_char_outside(pattern: str, allowed: str) -> bool:
    """True if every match of `pattern` contains a char outside `allowed`."""
    parsed = _parse_regex(pattern)
    if parsed is None:
        return False
    allowed_codes = frozenset(ord(ch) for ch in allowed)

    def forces(op: int, value: Any) -> bool:
        if op == LITERAL:
            return value not in allowed_codes
        if op == IN:
            return _char_class_excludes_all(value, allowed_codes)
        return False

    return _nodes_guarantee(parsed, forces)


def _char_class_excludes_all(items: list[_Node], allowed_codes: frozenset[int]) -> bool:
    """True if the class `[...]` matches no char in `allowed_codes`."""
    # Negated classes (`[^...]`) match almost anything, including allowed chars.
    if items[0][0] == sre.NEGATE:
        return False
    for op, value in items:
        if op == LITERAL:
            if value in allowed_codes:
                return False
        elif op == sre.RANGE:
            lo, hi = value
            if any(lo <= code <= hi for code in allowed_codes):
                return False
        else:
            # Categories like `\d` / `\w` may overlap the allowed set
            return False
    return True


@lru_cache
def update_quantifier(pattern: str, min_length: int | None, max_length: int | None) -> str:
    """`pattern` with its quantifiers narrowed to `min_length` / `max_length`, or unchanged when that fails."""
    # Regex repeats cannot express bounds this large, so they mean no limit.
    if max_length is not None and max_length >= MAXREPEAT:
        max_length = None
    if not pattern or (min_length in (None, 0) and max_length is None):
        return pattern

    try:
        parsed = sre_parse.parse(pattern)
        result = _transform(list(parsed), min_length, max_length)
        if result is None:
            return pattern
        global_flags = parsed.state.flags & ~_DEFAULT_FLAGS
        updated = _serialize(result, global_flags=global_flags)
        try:
            re.compile(updated)
        except (re.error, OverflowError):
            return pattern
        return updated
    except (re.error, InternalError):
        # Invalid pattern or unsupported opcode
        return pattern


_REGEX_META = set(r"\.^$*+?{}[]|()")


def _serialize(nodes: list[_Node], *, global_flags: int = 0) -> str:
    parts = []
    multi = len(nodes) > 1
    for op, value in nodes:
        s = _serialize_node((op, value))
        # An unwrapped `|` next to other nodes would extend to the end of the enclosing group
        if op == sre.BRANCH and multi:
            s = f"(?:{s})"
        parts.append(s)
    body = "".join(parts)
    if global_flags:
        prefix = _serialize_flags(global_flags, 0)
        return f"(?{prefix}){body}"
    return body


def _serialize_node(node: _Node) -> str:
    op, value = node
    match op, value:
        case sre.LITERAL, int():
            return _serialize_literal(value)
        case sre.NOT_LITERAL, int():
            return f"[^{_serialize_literal_in_class(value)}]"
        case sre.ANY, _:
            return "."
        case sre.AT, int():
            return _serialize_anchor(value)
        case sre.IN, list():
            return _serialize_in(value)
        case sre.BRANCH, tuple():
            return _serialize_branch(value)
        case sre.SUBPATTERN, tuple():
            return _serialize_subpattern(value)
        case op, tuple() if op in REPEATS:
            return _serialize_repeat(op, value)
        case sre.ASSERT, tuple():
            direction, subpattern = value
            inner = _serialize(list(subpattern))
            return f"(?<={inner})" if direction == -1 else f"(?={inner})"
        case sre.ASSERT_NOT, tuple():
            direction, subpattern = value
            inner = _serialize(list(subpattern))
            return f"(?<!{inner})" if direction == -1 else f"(?!{inner})"
        case sre.GROUPREF, int():
            return f"\\{value}"
        case sre.GROUPREF_EXISTS, tuple():
            group_id, yes_pattern, no_pattern = value
            yes = _serialize(list(yes_pattern))
            no = _serialize(list(no_pattern)) if no_pattern else None
            return f"(?({group_id}){yes}|{no})" if no is not None else f"(?({group_id}){yes})"
        case sre.ATOMIC_GROUP, _:
            return f"(?>{_serialize(list(value))})"
        case _:
            raise InternalError(f"Unsupported sre opcode: {op}")


def _serialize_literal(charcode: int, escaped: set[str] = _REGEX_META) -> str:
    ch = chr(charcode)
    if ch in escaped:
        return "\\" + ch
    if not ch.isprintable():
        if charcode <= 0xFF:
            return f"\\x{charcode:02x}"
        if charcode <= 0xFFFF:
            return f"\\u{charcode:04x}"
    return ch


def _serialize_anchor(anchor_type: int) -> str:
    match anchor_type:
        case sre.AT_BEGINNING | sre.AT_BEGINNING_STRING:
            return "^"
        case sre.AT_END | sre.AT_END_STRING:
            return "$"
        case sre.AT_BOUNDARY:
            return "\\b"
        case _:
            assert anchor_type == sre.AT_NON_BOUNDARY
            return "\\B"


def _serialize_in(items: list[_Node]) -> str:
    match items:
        case [(sre.NEGATE, _), *rest]:
            inner = "".join(_serialize_in_item(item) for item in rest)
            return f"[^{inner}]"
        case [(sre.CATEGORY, val)]:
            return _serialize_category(val)
        case rest:
            inner = "".join(_serialize_in_item(item) for item in rest)
            return f"[{inner}]"


def _serialize_in_item(node: _Node) -> str:
    op, value = node
    match op, value:
        case sre.LITERAL, int():
            return _serialize_literal_in_class(value)
        case sre.RANGE, (int() as lo, int() as hi):
            return f"{_serialize_literal_in_class(lo)}-{_serialize_literal_in_class(hi)}"
        case _:
            assert op == sre.CATEGORY
            return _serialize_category(value)


_CLASS_META = set(r"\]^[-")


def _serialize_literal_in_class(charcode: int) -> str:
    return _serialize_literal(charcode, _CLASS_META)


def _serialize_category(cat: int) -> str:
    match cat:
        case sre.CATEGORY_DIGIT:
            return "\\d"
        case sre.CATEGORY_NOT_DIGIT:
            return "\\D"
        case sre.CATEGORY_SPACE:
            return "\\s"
        case sre.CATEGORY_NOT_SPACE:
            return "\\S"
        case sre.CATEGORY_WORD:
            return "\\w"
        case _:
            assert cat == sre.CATEGORY_NOT_WORD
            return "\\W"


def _serialize_repeat(op: int, value: _RepeatValue) -> str:
    min_repeat, max_repeat, subpattern = value
    inner = _serialize_repeat_inner(subpattern)
    quantifier = _build_quantifier(min_repeat, max_repeat)
    match op:
        case sre.MIN_REPEAT:
            suffix = "?"
        case sre.POSSESSIVE_REPEAT:
            suffix = "+"
        case _:
            suffix = ""
    return inner + quantifier + suffix


def _serialize_repeat_inner(subpattern: list[_Node]) -> str:
    """Serialize the inner part of a repeat, wrapping in parens only when needed."""
    # `match` sequence patterns reject sre_parse's SubPattern objects
    items = list(subpattern)
    match items:
        case [(sre.SUBPATTERN, value)]:
            return _serialize_subpattern(value)
        case [(op, _)] if op in (LITERAL, NOT_LITERAL, IN, sre.ANY, sre.CATEGORY):
            # A single atom takes a quantifier without a group
            return _serialize_node(items[0])
        case _:
            return "(?:" + _serialize(items) + ")"


def _serialize_subpattern(value: _SubpatternValue) -> str:
    group_id, add_flags, del_flags, pattern = value
    inner = _serialize(pattern)
    flags = _serialize_flags(add_flags, del_flags)
    if group_id is None or group_id == 0:
        return f"(?{flags}:{inner})" if flags else f"(?:{inner})"
    return f"(?P<{group_id}>{inner})" if isinstance(group_id, str) else f"({inner})"


_FLAG_LETTERS: tuple[tuple[int, str], ...] = (
    (sre.SRE_FLAG_IGNORECASE, "i"),
    (sre.SRE_FLAG_LOCALE, "L"),
    (sre.SRE_FLAG_MULTILINE, "m"),
    (sre.SRE_FLAG_DOTALL, "s"),
    (sre.SRE_FLAG_UNICODE, "u"),
    (sre.SRE_FLAG_VERBOSE, "x"),
    (sre.SRE_FLAG_ASCII, "a"),
)

# Default flags set by sre_parse (Unicode mode)
_DEFAULT_FLAGS = sre.SRE_FLAG_UNICODE


def _serialize_flags(add_flags: int, del_flags: int) -> str:
    """Serialize inline flags like 'i', 'im', 'i-s'."""
    add = "".join(ch for flag, ch in _FLAG_LETTERS if add_flags & flag)
    sub = "".join(ch for flag, ch in _FLAG_LETTERS if del_flags & flag)
    if sub:
        return f"{add}-{sub}"
    return add


def _serialize_branch(value: _BranchValue) -> str:
    _, alternatives = value
    return "|".join(_serialize(alt) for alt in alternatives)


_AT_BEGINNING: _Node = (sre.AT, sre.AT_BEGINNING)
_AT_END: _Node = (sre.AT, sre.AT_END)
_CONTENT_OPS = (LITERAL, NOT_LITERAL, IN, sre.ANY, sre.SUBPATTERN, *REPEATS)


def _matches_empty_at_either_end(nodes: list[_Node]) -> bool:
    """Whether the pattern matches the empty string at the start or the end of any string, so every string."""
    if nodes and nodes[0] in (_AT_BEGINNING, (sre.AT, sre.AT_BEGINNING_STRING)):
        body = nodes[1:]
    elif nodes and nodes[-1] in (_AT_END, (sre.AT, sre.AT_END_STRING)):
        body = nodes[:-1]
    else:
        body = nodes
    return not _is_position_dependent(body) and _shortest_match_length(body) == 0


def _transform(parsed: list[_Node], min_length: int | None, max_length: int | None) -> list[_Node] | None:
    nodes = list(parsed)
    lookarounds = 0
    if nodes and nodes[0] == _AT_BEGINNING:
        while 1 + lookarounds < len(nodes) and nodes[1 + lookarounds][0] in (sre.ASSERT, sre.ASSERT_NOT):
            lookarounds += 1
    if lookarounds:
        # Lookarounds right after `^` consume nothing, so the length budget goes to what follows them;
        # they stay in place and keep ruling out what they rule out.
        transformed = _transform([nodes[0], *nodes[1 + lookarounds :]], min_length, max_length)
        if transformed is None:
            return None
        return [transformed[0], *nodes[1 : 1 + lookarounds], *transformed[1:]]
    # Narrowing a pattern that matches every string loses strings either way; widening the slots would rewrite
    # shapes that are otherwise left alone, so they keep the narrow rewrite.
    complete = not _matches_empty_at_either_end(nodes)
    leading = nodes[:1] if nodes and nodes[0][0] == sre.AT else []
    parts = nodes[len(leading) :]
    trailing = parts[-1:] if len(parts) > 1 and parts[-1][0] == sre.AT else []
    parts = parts[: len(parts) - len(trailing)]
    result: list[_Node] | None
    if len(parts) == 1:
        content = parts[0]
        anchored = bool(leading and trailing)
        if anchored:
            content = _any_character_as_dot(content)
        node = _transform_node(content, min_length, max_length, anchored=anchored, complete=complete)
        result = None if node is None else [node]
    elif parts and (leading or not trailing) and all(op in _CONTENT_OPS for op, _ in parts):
        result = _distribute_length(parts, min_length, max_length, complete=complete)
    else:
        result = None
    if result is None:
        return None
    if max_length is not None:
        # `pattern` is a substring match, so a quantifier enforces `max_length` only with both anchors.
        leading = leading or [_AT_BEGINNING]
        trailing = trailing or [_AT_END]
    return [*leading, *result, *trailing]


def _any_character_as_dot(node: _Node) -> _Node:
    r"""Write `[\w\W]` as `.`, on its own or repeated."""
    op, value = node
    if op == sre.IN and _matches_anything(value):
        return (sre.ANY, None)
    if op in REPEATS and len(value[2]) == 1 and value[2][0][0] == sre.IN and _matches_anything(value[2][0][1]):
        return (op, (value[0], value[1], [(sre.ANY, None)]))
    return node


def _transform_node(
    node: _Node, min_length: int | None, max_length: int | None, *, anchored: bool = False, complete: bool = True
) -> _Node | None:
    """Transform a single content node; `anchored` content matches exactly one char, so the budget may only narrow it."""
    op, value = node
    if op in REPEATS:
        return _transform_repeat(value, min_length, max_length, complete=complete)
    if op == sre.SUBPATTERN:
        # A group around a single item just relabels it - rewrite the item and put it back inside the group.
        group, add_flags, del_flags, inner = value
        inner_nodes = list(inner)
        if len(inner_nodes) != 1:
            return None
        result = _transform_node(inner_nodes[0], min_length, max_length, anchored=anchored, complete=complete)
        if result is None:
            return None
        return (sre.SUBPATTERN, (group, add_flags, del_flags, [result]))
    if op in (LITERAL, NOT_LITERAL, IN, sre.ANY):
        if anchored:
            return _transform_repeat((1, 1, [node]), min_length, max_length)
        if max_length != 0:
            return _wrap_as_repeat(node, min_length, max_length)
    return None


def _transform_repeat(
    value: _RepeatValue, min_length: int | None, max_length: int | None, *, complete: bool = True
) -> _Node | None:
    """Merge length constraints into repeat bounds."""
    min_repeat, max_repeat, subpattern = value
    inner_length = _shortest_match_length(subpattern)

    if inner_length == 0:
        if min_length is not None and min_length > 0:
            return None
        return (sre.MAX_REPEAT, (0, 0, subpattern))

    if max_length is not None and 0 < max_length < inner_length:
        return None

    fewest_repeats = None
    most_repeats = None
    # The fewest repetitions reaching `min_length` are the longest ones.
    inner_max_length = _longest_match_length(subpattern) if complete else inner_length
    if min_length is not None and inner_max_length == MAXREPEAT:
        fewest_repeats = min(min_length, 1)
    elif min_length is not None:
        fewest_repeats = -(-min_length // inner_max_length)
    if max_length is not None:
        most_repeats = max_length // inner_length

    final_min = min_repeat
    if fewest_repeats is not None:
        final_min = max(min_repeat, fewest_repeats)

    final_max = max_repeat
    if most_repeats is not None:
        final_max = most_repeats if max_repeat == MAXREPEAT else min(max_repeat, most_repeats)

    if final_min > final_max:
        return None

    # Outer bound unchanged (most_repeats >= max_repeat) with variable inner: maxLength unrepresentable.
    if final_max == max_repeat and max_repeat != MAXREPEAT and _has_variable_length(list(subpattern)):
        return None

    return (sre.MAX_REPEAT, (final_min, final_max, subpattern))


def _wrap_as_repeat(node: _Node, min_length: int | None, max_length: int | None) -> _Node:
    """Wrap a single-char node as a repeat."""
    min_repeat = 1 if min_length is None else max(min_length, 1)
    max_repeat = max_length if max_length is not None else MAXREPEAT
    return (sre.MAX_REPEAT, (min_repeat, max_repeat, [node]))


class _Slot(NamedTuple):
    """A quantified part of a pattern: how often it may repeat and how many characters one repetition takes."""

    # Where the part is among the others.
    position: int
    min_repeat: int
    max_repeat: int
    shortest: int
    longest: int


def _distribute_length(
    parts: list[_Node], min_length: int | None, max_length: int | None, *, complete: bool = True
) -> list[_Node] | None:
    """Distribute a length budget across the quantified parts; the caller adds any anchors."""
    if any(op == sre.POSSESSIVE_REPEAT for op, _ in parts):
        # A possessive part gives no characters back, so a rewritten count would accept strings the pattern rejects.
        return None
    fixed_length = 0
    slots: list[_Slot] = []

    for idx, (op, value) in enumerate(parts):
        repeat = value if op in REPEATS else None
        if op in (LITERAL, NOT_LITERAL, IN, sre.ANY):
            fixed_length += 1
        elif op == sre.SUBPATTERN:
            inner_nodes = list(value[3])
            if len(inner_nodes) == 1 and inner_nodes[0][0] in REPEATS:
                if inner_nodes[0][0] == sre.POSSESSIVE_REPEAT:
                    return None
                repeat = inner_nodes[0][1]
            else:
                inner_min = _shortest_match_length(inner_nodes)
                if inner_min != _longest_match_length(inner_nodes):
                    # Only a group of a known length can be paid for out of the budget.
                    return None
                fixed_length += inner_min
        if repeat is not None:
            min_repeat, max_repeat, subpattern = repeat
            shortest = _shortest_match_length(subpattern)
            longest = _longest_match_length(list(subpattern))
            slots.append(_Slot(idx, min_repeat, max_repeat, shortest, longest))

    remaining_min = None if min_length is None else min_length - fixed_length
    remaining_max = None if max_length is None else max_length - fixed_length

    if (remaining_min is not None and remaining_min < 0) or (remaining_max is not None and remaining_max < 0):
        return None

    # Pinned slots keep their bounds:
    #   - unbounded inner length (e.g. `[|]+` inside): no outer count enforces length, so keep a superset;
    #   - variable inner length with an exact length: the DP cannot split a per-repetition range;
    #   - optional fixed-inner slots in range cases: `^geo:\w*\*?$` loses "geo:abc*" when `\*?` collapses to `\*{0}`.
    # A variable inner length with a finite max (e.g. `(aa|bbb)`) stays unpinned; its max bounds the outer count.
    exact_length = remaining_min == remaining_max
    pinned: set[_Slot] = set()
    # Slots dropped to zero repetitions; left open-ended, generation hunts forever for the only matches that fit.
    collapsed: set[_Slot] = set()
    has_unbounded_pinned = False
    for slot in slots:
        inner_variable = slot.shortest != slot.longest
        if exact_length and inner_variable and slot.min_repeat == 0 and slot.shortest > 0:
            # Every repetition costs a character the other slots already spent - unless it can match empty.
            collapsed.add(slot)
        elif inner_variable and slot.longest == MAXREPEAT:
            pinned.add(slot)
            has_unbounded_pinned = True
        elif inner_variable and exact_length:
            pinned.add(slot)
            # The DP cannot use the inner range; the rewrite is a superset that no longer enforces exact length.
            has_unbounded_pinned = True
        elif not exact_length and slot.min_repeat == 0 and 0 < slot.max_repeat < MAXREPEAT and not inner_variable:
            pinned.add(slot)

    open_slots = [slot for slot in slots if slot not in pinned and slot not in collapsed]
    if not open_slots:
        # Nothing to narrow: the rewrite would re-emit the original bounds.
        return None
    pinned_min = sum(slot.min_repeat * slot.shortest for slot in pinned)
    open_min = None if remaining_min is None else max(0, remaining_min - pinned_min)
    # Pinned slots may exceed their minimum, so the total can't hit maxLength exactly; an open end overshoots far.
    if remaining_max is None:
        open_max = None
    elif has_unbounded_pinned:
        open_max = max(0, remaining_max - pinned_min)
    else:
        open_max = remaining_max - sum(slot.max_repeat * slot.shortest for slot in pinned)
        if open_max < 0:
            return None
    open_distribution = _distribute_length_constraints(open_slots, open_min, open_max)
    if not open_distribution:
        return None
    remaining = iter(open_distribution)
    distribution = [
        (0, 0) if slot in collapsed else (slot.min_repeat, slot.max_repeat) if slot in pinned else next(remaining)
        for slot in slots
    ]

    # A narrow rewrite must still let an optional part be skipped; requiring it loses every value without it.
    forced_optional = any(
        slot.min_repeat == 0 < new_min and slot.max_repeat != MAXREPEAT
        for slot, (new_min, _) in zip(slots, distribution, strict=True)
    )
    if (complete or forced_optional) and not exact_length:
        distribution = _cover_needed_counts(distribution, slots, fixed_length, min_length, max_length)

    new_parts = list(parts)
    for slot, (new_min, new_max) in zip(slots, distribution, strict=True):
        # An exact length picks one concrete shape, so an optional sibling may collapse to `{0}`.
        if slot not in pinned and not exact_length and slot.max_repeat != 0 and new_max == 0:
            return None
        op, value = parts[slot.position]
        if op == sre.SUBPATTERN:
            # The rewritten repeat goes back inside its group.
            group, add_flags, del_flags, inner = value
            rewritten = (sre.MAX_REPEAT, (new_min, new_max, inner[0][1][2]))
            new_parts[slot.position] = (sre.SUBPATTERN, (group, add_flags, del_flags, [rewritten]))
        else:
            new_parts[slot.position] = (sre.MAX_REPEAT, (new_min, new_max, value[2]))

    return new_parts


def _cover_needed_counts(
    distribution: list[tuple[int, int]],
    slots: list[_Slot],
    fixed_length: int,
    min_length: int | None,
    max_length: int | None,
) -> list[tuple[int, int]]:
    """Widen each slot, within its original bounds, to every count a string within the length bounds may use."""
    # `None` marks a part with no longest match.
    longest_parts = [
        0
        if slot.max_repeat == 0 or slot.longest == 0
        else None
        if MAXREPEAT in (slot.max_repeat, slot.longest)
        else slot.max_repeat * slot.longest
        for slot in slots
    ]
    shortest = fixed_length + sum(slot.min_repeat * slot.shortest for slot in slots)
    unbounded_parts = longest_parts.count(None)
    longest_finite = fixed_length + sum(part for part in longest_parts if part is not None)
    widened = []
    for (new_min, new_max), slot, longest_part in zip(distribution, slots, longest_parts, strict=True):
        if slot.longest == 0:
            # Takes no characters, so length says nothing about how often it repeats.
            widened.append((new_min, new_max))
            continue
        low = slot.min_repeat
        # What the other parts cannot reach on their own, this slot has to make up.
        if min_length is not None and longest_part is not None and unbounded_parts == 0:
            missing_length = min_length - (longest_finite - longest_part)
            if missing_length > 0:
                low = max(low, -(-missing_length // slot.longest))
        elif min_length is not None and longest_part is None and unbounded_parts == 1:
            missing_length = min_length - longest_finite
            if missing_length > 0:
                low = max(low, 1 if slot.longest == MAXREPEAT else -(-missing_length // slot.longest))
        high = slot.max_repeat
        if max_length is not None and slot.shortest > 0:
            high = min(high, (max_length - shortest + slot.min_repeat * slot.shortest) // slot.shortest)
        widened.append((min(new_min, low), max(new_max, high)))
    return widened


def _matches_anything(value: list[_Node]) -> bool:
    """True for a class pairing a category with its negation, which matches any character."""
    return value in (
        [(sre.CATEGORY, sre.CATEGORY_WORD), (sre.CATEGORY, sre.CATEGORY_NOT_WORD)],
        [(sre.CATEGORY, sre.CATEGORY_SPACE), (sre.CATEGORY, sre.CATEGORY_NOT_SPACE)],
        [(sre.CATEGORY, sre.CATEGORY_DIGIT), (sre.CATEGORY, sre.CATEGORY_NOT_DIGIT)],
        [(sre.CATEGORY, sre.CATEGORY_NOT_WORD), (sre.CATEGORY, sre.CATEGORY_WORD)],
        [(sre.CATEGORY, sre.CATEGORY_NOT_SPACE), (sre.CATEGORY, sre.CATEGORY_SPACE)],
        [(sre.CATEGORY, sre.CATEGORY_NOT_DIGIT), (sre.CATEGORY, sre.CATEGORY_DIGIT)],
    )


def _distribute_length_constraints(
    slots: list[_Slot], min_length: int | None, max_length: int | None
) -> list[tuple[int, int]] | None:
    if min_length is not None and min_length == max_length:
        return _distribute_exact_length(slots, min_length)
    return _distribute_length_range(slots, min_length, max_length)


def _distribute_exact_length(slots: list[_Slot], target: int) -> list[tuple[int, int]] | None:
    """Find exact repetition counts that sum to target length via dynamic programming."""
    dp: dict[tuple[int, int], list[tuple[int, ...]] | None] = {}

    def find_valid_combination(pos: int, remaining: int) -> list[tuple[int, ...]] | None:
        if (pos, remaining) in dp:
            return dp[(pos, remaining)]

        if pos == len(slots):
            return [()] if remaining == 0 else None

        _, min_repeat, max_repeat, repeat_length, _ = slots[pos]

        if max_repeat == MAXREPEAT:
            max_repeat = remaining // repeat_length + 1 if repeat_length > 0 else remaining + 1

        # Optional slots try non-zero counts first: length 3 of `^[a-z]*-[0-9]*$` gives `[a-z]{1}-[0-9]{1}`.
        if min_repeat == 0 and max_repeat > 0 and repeat_length > 0:
            counts: range | tuple[int, ...] = (*range(1, max_repeat + 1), 0)
        else:
            counts = range(min_repeat, max_repeat + 1)

        for repeat_count in counts:
            used_length = repeat_count * repeat_length
            if used_length > remaining:
                continue

            rest = find_valid_combination(pos + 1, remaining - used_length)
            if rest is not None:
                dp[(pos, remaining)] = [(repeat_count,) + r for r in rest]
                return dp[(pos, remaining)]

        dp[(pos, remaining)] = None
        return None

    distribution = find_valid_combination(0, target)
    if distribution:
        return [(length, length) for length in distribution[0]]
    return None


def _distribute_length_range(
    slots: list[_Slot], min_length: int | None, max_length: int | None
) -> list[tuple[int, int]] | None:
    """Split a min/max length budget across quantifiers: greedy first, balanced when greedy starves a sibling.

    The upper budget uses the longest repetitions, so each outer count bounds its slot's contribution.
    """
    greedy = _greedy_distribute_range(slots, min_length, max_length)
    # A starved sibling (`{0}`) or a greedy failure means a contested budget; balancing needs a finite `max_length`.
    needs_balance = max_length is not None and (
        greedy is None
        or any(new_max == 0 and slot.max_repeat > 0 for slot, (_, new_max) in zip(slots, greedy, strict=True))
    )
    if needs_balance:
        balanced = _balanced_distribute_range(slots, min_length, max_length)
        if balanced is not None:
            return balanced
        return greedy
    if greedy is None or max_length is None:
        return greedy
    # Greedy caps each slot by what earlier slots could take; a slot may use whatever its siblings' minimums leave.
    min_chars = sum(part_min * slot.shortest for (part_min, _), slot in zip(greedy, slots, strict=True))
    widened = []
    for (part_min, part_max), slot in zip(greedy, slots, strict=True):
        if part_max != MAXREPEAT and 0 < slot.longest < MAXREPEAT:
            part_max = min(slot.max_repeat, (max_length - min_chars + part_min * slot.shortest) // slot.longest)
        widened.append((part_min, part_max))
    return widened


def _greedy_distribute_range(
    slots: list[_Slot], min_length: int | None, max_length: int | None
) -> list[tuple[int, int]] | None:
    """Single-pass greedy: each slot maxes out before moving on."""
    result = []
    remaining_min = min_length or 0
    remaining_max = MAXREPEAT if max_length is None else max_length

    for _, min_repeat, max_repeat, shortest, longest in slots:
        if shortest == 0 and longest == 0:
            result.append((0, 0))
            continue

        if remaining_min > 0 and shortest > 0:
            part_min = min(max_repeat, max(min_repeat, -(-remaining_min // shortest)))
        else:
            part_min = min_repeat

        if remaining_max < MAXREPEAT and longest != MAXREPEAT and longest > 0:
            part_max = min(max_repeat, remaining_max // longest)
        else:
            part_max = max_repeat

        if part_min > part_max:
            return None

        result.append((part_min, part_max))

        remaining_min = max(0, remaining_min - part_min * shortest)
        if part_max != MAXREPEAT and longest != MAXREPEAT:
            remaining_max -= part_max * longest

    if remaining_min > 0 or remaining_max < 0:
        return None

    return result


def _balanced_distribute_range(
    slots: list[_Slot], min_length: int | None, max_length: int | None
) -> list[tuple[int, int]] | None:
    """Give each slot the budget minus its siblings' minimums; an even split would reject skewed valid strings.

    The combined max may exceed `max_length`, so callers keep the schema's `maxLength` to enforce the total.
    """
    # Callers reach this only with a finite budget and at least one slot.
    assert slots and max_length is not None and max_length < MAXREPEAT
    min_chars = sum(slot.min_repeat * slot.shortest for slot in slots)

    # Only required slots share the min budget; forcing an optional slot would reject strings the schema accepts.
    required_slots_left = sum(1 for slot in slots if slot.min_repeat > 0 and slot.shortest > 0)

    result = []
    remaining_min = min_length or 0

    for _, min_repeat, max_repeat, shortest, longest in slots:
        if shortest == 0 and longest == 0:
            result.append((0, 0))
            continue

        # Finite: unbounded slots are pinned upstream and `max_length` is finite here.
        part_max = min(max_repeat, max(0, max_length - min_chars + min_repeat * shortest) // longest)

        if min_repeat == 0:
            part_min = 0
        elif remaining_min > 0 and shortest > 0 and required_slots_left > 0:
            share_chars = -(-remaining_min // required_slots_left)
            needed_ticks = -(-share_chars // shortest)
            part_min = max(min_repeat, min(part_max, needed_ticks))
            required_slots_left -= 1
        else:
            part_min = min_repeat
            if min_repeat > 0:
                required_slots_left -= 1

        if part_min > part_max:
            return None

        result.append((part_min, part_max))
        remaining_min = max(0, remaining_min - part_min * shortest)

    if remaining_min > 0:
        return None

    return result


def _shortest_match_length(subpattern: list[_Node]) -> int:
    total = 0
    for op, value in subpattern:
        if op in [LITERAL, NOT_LITERAL, IN, sre.ANY]:
            total += 1
        elif op == sre.SUBPATTERN:
            _, _, _, inner_pattern = value
            total += _shortest_match_length(inner_pattern)
        elif op in REPEATS:
            min_repeat, _, inner_pattern = value
            inner_min = _shortest_match_length(inner_pattern)
            total += min_repeat * inner_min
        elif op == sre.BRANCH:
            _, alternatives = value
            branch_min = min(_shortest_match_length(list(alt)) for alt in alternatives)
            total += branch_min
    return total


def _longest_match_length(subpattern: list[_Node]) -> int:
    """Maximum length one repetition adds, or `MAXREPEAT` when unbounded."""
    total = 0
    for op, value in subpattern:
        if op in [LITERAL, NOT_LITERAL, IN, sre.ANY]:
            total += 1
        elif op == sre.SUBPATTERN:
            _, _, _, inner_pattern = value
            inner_max = _longest_match_length(list(inner_pattern))
            if inner_max == MAXREPEAT:
                return MAXREPEAT
            total += inner_max
        elif op in REPEATS:
            _, max_repeat, inner_pattern = value
            if max_repeat == 0:
                # Never repeated, so however long the inner pattern could get, none of it is matched.
                continue
            if max_repeat == MAXREPEAT:
                return MAXREPEAT
            inner_max = _longest_match_length(list(inner_pattern))
            if inner_max == MAXREPEAT:
                return MAXREPEAT
            total += max_repeat * inner_max
        elif op == sre.BRANCH:
            _, alternatives = value
            alt_maxes = [_longest_match_length(list(alt)) for alt in alternatives]
            if MAXREPEAT in alt_maxes:
                return MAXREPEAT
            total += max(alt_maxes)
    return total


def _has_variable_length(nodes: list[_Node]) -> bool:
    """True if `nodes` contain a non-fixed repeat or a branch."""
    for op, value in nodes:
        if op in REPEATS:
            min_repeat, max_repeat, inner = value
            if min_repeat != max_repeat:
                return True
            if _has_variable_length(list(inner)):
                return True
        elif op == sre.SUBPATTERN:
            _, _, _, inner = value
            if _has_variable_length(list(inner)):
                return True
        elif op == sre.BRANCH:
            return True
    return False


def _build_quantifier(minimum: int | None, maximum: int | None) -> str:
    if maximum == MAXREPEAT or maximum is None:
        return f"{{{minimum or 0},}}"
    if minimum == maximum:
        return f"{{{minimum}}}"
    return f"{{{minimum or 0},{maximum}}}"


# Every length a pattern can match is tracked as one bit of an integer, so lengths past this point
# would make the walk cost more than the search it is meant to replace.
_MAX_ANALYSED_LENGTH = 4096


def _length_analysis_limit(min_length: int | None, max_length: int | None) -> int | None:
    """The highest length worth walking for this window, or `None` when the window is out of reach."""
    highest = min_length if max_length is None else max_length
    if highest is None or highest > _MAX_ANALYSED_LENGTH:
        return None
    return highest


def _window_mask(min_length: int | None, max_length: int | None, limit: int) -> int:
    low = min_length or 0
    high = limit if max_length is None else min(max_length, limit)
    if low > high:
        return 0
    return ((1 << (high - low + 1)) - 1) << low


def _concat_lengths(left: int, right: int, limit: int) -> int:
    """Lengths reachable by putting a `left` match in front of a `right` one."""
    if left == 0 or right == 0:
        return 0
    full = (1 << (limit + 1)) - 1
    # The unbroken run of lengths at the top shifts as one block, so only the gapped part below costs steps.
    dense_from = (full & ~left).bit_length()
    lowest_right = (right & -right).bit_length() - 1
    result = (full << (dense_from + lowest_right)) & full
    head = left & ((1 << dense_from) - 1)
    while head:
        result |= right << ((head & -head).bit_length() - 1)
        head &= head - 1
    return result & full


def _power_lengths(base: int, exponent: int, limit: int) -> int:
    """Lengths reachable by putting `exponent` matches of `base` in a row.

    Callers cap `exponent` so the shortest run fits under `limit`, keeping every intermediate product non-empty.
    """
    result = 1
    while exponent:
        if exponent & 1:
            result = _concat_lengths(result, base, limit)
        exponent >>= 1
        if exponent:
            base = _concat_lengths(base, base, limit)
    return result


def _repeat_lengths(inner: int, min_repeat: int, max_repeat: int, limit: int) -> int:
    if inner == 0:
        # The body matches nothing, so skipping it entirely is all that is left.
        return 1 if min_repeat == 0 else 0
    if inner == 1:
        return 1
    lowest = (inner & -inner).bit_length() - 1
    if lowest > 0 and min_repeat > limit // lowest:
        return 0
    base = _power_lengths(inner, min(min_repeat, limit), limit)
    extra = limit if max_repeat == MAXREPEAT else min(max_repeat - min_repeat, limit)
    if extra <= 0:
        return base
    # Letting the body match empty turns "up to `extra` more repetitions" into a single power.
    return _concat_lengths(base, _power_lengths(inner | 1, extra, limit), limit)


def _node_lengths(node: _Node, limit: int) -> int | None:
    """Lengths a single node can match, or `None` when it contains something the walk cannot follow."""
    op, value = node
    if op in (LITERAL, NOT_LITERAL, IN, sre.ANY):
        return 0b10
    # Anchors and lookarounds match no characters; ignoring their conditions only allows more lengths.
    if op in (sre.AT, sre.ASSERT, sre.ASSERT_NOT):
        return 0b1
    if op == sre.SUBPATTERN:
        return _nodes_lengths(list(value[3]), limit)
    if op in REPEATS:
        min_repeat, max_repeat, subpattern = value
        inner = _nodes_lengths(list(subpattern), limit)
        if inner is None:
            return None
        return _repeat_lengths(inner, min_repeat, max_repeat, limit)
    if op == sre.BRANCH:
        total = 0
        for alternative in value[1]:
            current = _nodes_lengths(list(alternative), limit)
            if current is None:
                return None
            total |= current
        return total
    if op == sre.ATOMIC_GROUP:
        return _nodes_lengths(list(value), limit)
    return None


def _nodes_lengths(nodes: list[_Node], limit: int) -> int | None:
    result = 1
    for node in nodes:
        current = _node_lengths(node, limit)
        if current is None:
            return None
        result = _concat_lengths(result, current, limit)
        if result == 0:
            return 0
    return result


@lru_cache(maxsize=256)
def _pattern_lengths(pattern: str, limit: int) -> int | None:
    parsed = _parse_regex(pattern)
    if parsed is None:
        return None
    return _nodes_lengths(parsed, limit)


@lru_cache(maxsize=256)
def pattern_length_is_unreachable(pattern: str, min_length: int | None, max_length: int | None) -> bool:
    """Whether no string with a length in the window matches the pattern end to end; unknown constructs give False.

    Catches windows inside a gap between reachable lengths, where generation would spend its whole budget.
    """
    limit = _length_analysis_limit(min_length, max_length)
    if limit is None:
        return False
    reachable = _pattern_lengths(pattern, limit)
    if reachable is None:
        return False
    return not reachable & _window_mask(min_length, max_length, limit)


def _pick_length(available: int, rest: int, remaining: int) -> int | None:
    """The shortest this node can be while leaving the rest of the pattern a length it can reach."""
    candidates = available & ((1 << (remaining + 1)) - 1)
    while candidates:
        choice = (candidates & -candidates).bit_length() - 1
        if rest >> (remaining - choice) & 1:
            return choice
        candidates &= candidates - 1
    return None


def _restrict_nodes(nodes: list[_Node], target: int, limit: int) -> list[_Node] | None:
    """The nodes narrowed to matches of exactly `target` characters, or `None` when the shape resists."""
    lengths = []
    for node in nodes:
        current = _node_lengths(node, limit)
        # Reached only after the walk vetted these very nodes, so a length is always there.
        assert current is not None
        lengths.append(current)
    # What the nodes after each position can still match, so no choice strands the remainder.
    suffixes = [1] * (len(nodes) + 1)
    for index in range(len(nodes) - 1, -1, -1):
        suffixes[index] = _concat_lengths(lengths[index], suffixes[index + 1], limit)
    result: list[_Node] = []
    remaining = target
    for index, node in enumerate(nodes):
        choice = _pick_length(lengths[index], suffixes[index + 1], remaining)
        if choice is None:
            return None
        restricted = _restrict_node(node, choice, limit)
        if restricted is None:
            return None
        result.extend(restricted)
        remaining -= choice
    return result if remaining == 0 else None


def _restrict_node(node: _Node, length: int, limit: int) -> list[_Node] | None:
    op, value = node
    if op in (sre.AT, sre.ASSERT, sre.ASSERT_NOT):
        return [node] if length == 0 else None
    if op in (LITERAL, NOT_LITERAL, IN, sre.ANY):
        return [node] if length == 1 else None
    if op == sre.SUBPATTERN:
        group, add_flags, del_flags, inner = value
        restricted = _restrict_nodes(list(inner), length, limit)
        if restricted is None:
            return None
        return [(sre.SUBPATTERN, (group, add_flags, del_flags, restricted))]
    if op == sre.BRANCH:
        for alternative in value[1]:
            restricted = _restrict_nodes(list(alternative), length, limit)
            if restricted is not None:
                return [(sre.BRANCH, (None, [restricted]))]
        return None
    # A possessive part gives no characters back, so a rewritten count would accept strings the pattern rejects.
    if op in REPEATS and op != sre.POSSESSIVE_REPEAT:
        return _restrict_repeat(value, length, limit)
    return None


def _split_repeat_length(
    inner: int, length: int, min_count: int, max_count: int
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Two body lengths and how often to repeat each one to get `length` characters in total.

    Splits that need three different body lengths are not found.
    """
    shortest = (inner & -inner).bit_length() - 1
    max_count = min(max_count, length // max(shortest, 1))
    for count in range(min_count, max(min_count, max_count) + 1):
        # The body lengths closest to an even split, from below and from above.
        shorter = (inner & ((1 << (length // count + 1)) - 1)).bit_length() - 1
        even = -(-length // count)
        above = inner >> even
        longer = even + (above & -above).bit_length() - 1
        missing = length - count * shorter
        if missing == 0:
            return (longer, 0), (shorter, count)
        longer_count, remainder = divmod(missing, longer - shorter)
        if remainder == 0:
            return (longer, longer_count), (shorter, count - longer_count)
    return None


def _restrict_repeat(value: _RepeatValue, length: int, limit: int) -> list[_Node] | None:
    min_repeat, max_repeat, subpattern = value
    body = list(subpattern)
    inner = _nodes_lengths(body, limit)
    if inner is None or inner == 0:
        # A body matching nothing leaves only the option of skipping the repeat altogether.
        return [] if inner == 0 and min_repeat == 0 else None
    lowest = (inner & -inner).bit_length() - 1
    highest = inner.bit_length() - 1
    # Empty repetitions add no text, so dropping them is exact unless they contain anchors or lookarounds.
    if lowest == 0 and min_repeat > 0 and _is_position_dependent(body):
        return None
    if length == 0:
        return [] if min_repeat == 0 or lowest == 0 else None
    has_gaps = inner != ((1 << (highest - lowest + 1)) - 1) << lowest
    # Values drawn for a lookahead repeat its text, so they miss the length computed here.
    if has_gaps and _is_position_dependent(body):
        return None
    pieces = _split_repeat_length(inner, length, max(min_repeat, 1, -(-length // highest)), max_repeat)
    if pieces is None:
        return None
    parts: list[_Node] = []
    for piece_length, piece_count in pieces:
        if piece_count == 0 or piece_length == 0:
            continue
        piece = _restrict_nodes(body, piece_length, limit)
        if piece is None:
            return None
        parts.append((sre.MAX_REPEAT, (piece_count, piece_count, piece)))
    return parts


# Characters tried, in order, for each position of an example string.
_EXAMPLE_CHARACTERS = string.ascii_lowercase + string.printable


def _example_string(nodes: list[_Node]) -> str:
    """A match of pinned nodes, skipping zero-width checks; a class no tried character fits leaves it short."""
    parts = []
    for node in nodes:
        op, value = node
        if op == LITERAL:
            parts.append(chr(value))
        elif op in (NOT_LITERAL, IN, sre.ANY):
            compiled = re.compile(_serialize([node]))
            parts.append(next((character for character in _EXAMPLE_CHARACTERS if compiled.fullmatch(character)), ""))
        elif op == sre.SUBPATTERN:
            parts.append(_example_string(list(value[3])))
        elif op == sre.BRANCH:
            parts.append(_example_string(list(value[1][0])))
        elif op in REPEATS:
            parts.append(_example_string(list(value[2])) * value[0])
    return "".join(parts)


@lru_cache(maxsize=256)
def pin_pattern_length(pattern: str, min_length: int | None, max_length: int | None) -> str:
    """Rewrite the pattern so every match has one length inside the window; resisting shapes come back unchanged.

    Rejection sampling never reaches a window far from the lengths the pattern produces on its own.
    """
    limit = _length_analysis_limit(min_length, max_length)
    if limit is None:
        return pattern
    try:
        parsed = sre_parse.parse(pattern)
        nodes = list(parsed)
        reachable = _nodes_lengths(nodes, limit)
        if reachable is None:
            return pattern
        window = reachable & _window_mask(min_length, max_length, limit)
        if window == 0:
            return pattern
        restricted = _restrict_nodes(nodes, (window & -window).bit_length() - 1, limit)
        if restricted is None:
            return pattern
        updated = _serialize(restricted, global_flags=parsed.state.flags & ~_DEFAULT_FLAGS)
        compiled = re.compile(updated)
        # Anchors and lookarounds may reject every string of the pinned shape, so keep it only once one passes.
        if _is_position_dependent(nodes) and compiled.fullmatch(_example_string(restricted)) is None:
            return pattern
        return updated
    except (re.error, InternalError):
        return pattern


# Drawing a repeat costs up to three units of the generation buffer per character, for twice its minimum on average when
# it has no upper bound. From this length on, one repeat could use a fifth of the buffer.
_LONG_REPEAT_LENGTH = INTERNAL_BUFFER_SIZE // 32
# How many characters of a long repeat are drawn, at least and at most. Text drawn for a lookahead takes some of them.
_DRAWN_REPEAT_LENGTH = 16
_MAX_DRAWN_REPEAT_LENGTH = 48
_BACK_REFERENCE = re.compile(r"\\[1-9]")


class _MissingCopies(NamedTuple):
    """Repetitions cut from the long repeats of a pattern."""

    # The pattern with a group around each shortened repetition.
    compiled: re.Pattern[str]
    # Group, from left to right -> how many copies of it are missing.
    counts: dict[str, int]

    def add_to(self, value: str) -> str:
        match = self.compiled.search(value)
        if match is None:
            return value
        parts = []
        position = 0
        for group, count in self.counts.items():
            start, end = match.span(group)
            # Negative when the match took another alternative.
            if start >= 0:
                parts += [value[position:end], value[start:end] * count]
                position = end
        return "".join([*parts, value[position:]])


class ShortenedPattern(NamedTuple):
    """A pattern with its long repeats cut short, and what makes its matches as long as the original asks for."""

    compiled: re.Pattern[str]
    # Repeats inside another long repeat come first.
    missing: list[_MissingCopies]

    def lengthen(self, value: str) -> str:
        """The value with every shortened repeat brought back to its length by copies of its last repetition."""
        for missing in self.missing:
            value = missing.add_to(value)
        return value


def shorten_long_repeats(compiled: re.Pattern[str]) -> ShortenedPattern:
    """The pattern with only a few repetitions left in each long repeat; other patterns stay as they are."""
    unchanged = ShortenedPattern(compiled, [])
    # A back-reference repeats the text of a group, so copies added to only one of them would break the match.
    if _BACK_REFERENCE.search(compiled.pattern) is not None:
        return unchanged
    counts: dict[str, int] = {}
    nodes = _shorten_nodes(list(sre_parse.parse(compiled.pattern, compiled.flags)), counts)
    if not counts:
        return unchanged
    try:
        # A serialized pattern is never in the verbose form, where a literal space means nothing.
        shortened = re.compile(anchor_end_of_string(_serialize(nodes)), compiled.flags & ~re.VERBOSE)
    except InternalError:
        return unchanged
    # The repetition left of a long repeat may contain another one.
    inner = shorten_long_repeats(shortened)
    return ShortenedPattern(inner.compiled, [*inner.missing, _MissingCopies(shortened, counts)])


def _shorten_nodes(nodes: list[_Node], counts: dict[str, int]) -> list[_Node]:
    """Shorten the long repeats that occur at most once in a match, and count the repetitions cut."""
    result: list[_Node] = []
    for op, value in nodes:
        if op == sre.SUBPATTERN:
            *group, inner = value
            value = (*group, _shorten_nodes(list(inner), counts))
        elif op == sre.BRANCH:
            value = (value[0], [_shorten_nodes(list(alternative), counts) for alternative in value[1]])
        elif op in REPEATS:
            value = _shorten_repeat(value, counts)
        result.append((op, value))
    return result


def _shorten_repeat(value: _RepeatValue, counts: dict[str, int]) -> _RepeatValue:
    min_repeat, max_repeat, subpattern = value
    body = list(subpattern)
    if max_repeat == 1:
        return (min_repeat, max_repeat, _shorten_nodes(body, counts))
    body_length = _shortest_match_length(body)
    # Lengthening builds the whole string in memory, which needs a limit.
    if min_repeat < 2 or not _LONG_REPEAT_LENGTH <= min_repeat * body_length <= MAX_STRING_LENGTH:
        return value
    fewest = max(_DRAWN_REPEAT_LENGTH // body_length, 1)
    most = max(_MAX_DRAWN_REPEAT_LENGTH // body_length, 1)
    group = f"repeat{len(counts)}"
    counts[group] = min_repeat - fewest
    return (fewest, min(most, fewest + max_repeat - min_repeat), [(sre.SUBPATTERN, (group, 0, 0, body))])


_ANY_TEXT: _Node = (sre.MAX_REPEAT, (0, MAXREPEAT, [(sre.ANY, None)]))


def extend_unanchored_ends(pattern: str) -> str:
    """Write out the text a string may contain around a match of `pattern`; anchored ends stay closed."""
    parsed = sre_parse.parse(pattern)
    nodes = list(parsed)
    if not nodes or nodes[0] not in (_AT_BEGINNING, (sre.AT, sre.AT_BEGINNING_STRING)):
        nodes.insert(0, _ANY_TEXT)
    if nodes[-1] not in (_AT_END, (sre.AT, sre.AT_END_STRING)):
        nodes.append(_ANY_TEXT)
    if len(nodes) == len(parsed):
        return pattern
    return _serialize(nodes, global_flags=parsed.state.flags & ~_DEFAULT_FLAGS)


@lru_cache(maxsize=256)
def without_lookaheads(pattern: str) -> str | None:
    """The pattern without its top-level `(?=...)` conditions, or `None` when it has none."""
    parsed = sre_parse.parse(pattern)
    nodes = [node for node in parsed if not (node[0] == sre.ASSERT and node[1][0] == 1)]
    if len(nodes) == len(parsed):
        return None
    try:
        updated = _serialize(nodes, global_flags=parsed.state.flags & ~_DEFAULT_FLAGS)
        re.compile(updated)
    except (re.error, InternalError):
        # A back-reference to a group inside a dropped condition points nowhere.
        return None
    return updated


def _single_char_text(node: _Node) -> str | None:
    """Regex text for a node that matches exactly one character, or `None` for any other node."""
    return _serialize_node(node) if node[0] in (sre.ANY, LITERAL, NOT_LITERAL, IN) else None


def _anywhere_char_text(assertion: _Node) -> str | None:
    """The character class of a `(?=.*X)` / `(?!.*X)` body, or `None` for any other lookaround."""
    direction, subpattern = assertion
    nodes = list(subpattern)
    if direction != 1 or len(nodes) != 2:
        return None
    (repeat_op, repeat), char = nodes
    if repeat_op not in (sre.MIN_REPEAT, sre.MAX_REPEAT) or repeat[:2] != (0, MAXREPEAT):
        return None
    if list(repeat[2]) != [(sre.ANY, None)]:
        return None
    return _single_char_text(char)


@dataclass(frozen=True)
class CharacterRules:
    """A pattern of the `^(?=.*[a-z])(?!.*[@])[a-zA-Z0-9]{m,n}$` shape, split into the characters it asks for."""

    # Classes each match must hold at least one character of.
    required: tuple[str, ...]
    # Classes no character of a match may belong to.
    forbidden: tuple[str, ...]
    # The class every character comes from.
    body: str
    min_size: int
    max_size: int | None


@lru_cache(maxsize=256)
def character_rules(pattern: str) -> CharacterRules | None:
    """Split `pattern` into per-character rules, or `None` when it is not one class repeated behind lookaheads."""
    nodes = _parse_regex(pattern) or []
    if nodes and nodes[0] in ((sre.AT, sre.AT_BEGINNING), (sre.AT, sre.AT_BEGINNING_STRING)):
        nodes = nodes[1:]
    if nodes and nodes[-1] == (sre.AT, sre.AT_END_STRING):
        nodes = nodes[:-1]
    if len(nodes) < 2:
        return None
    *lookarounds, last = nodes
    required: list[str] = []
    forbidden: list[str] = []
    for op, assertion in lookarounds:
        text = _anywhere_char_text(assertion) if op in (sre.ASSERT, sre.ASSERT_NOT) else None
        if text is None:
            return None
        (required if op == sre.ASSERT else forbidden).append(text)
    op, value = last
    if op not in (sre.MIN_REPEAT, sre.MAX_REPEAT) or len(value[2]) != 1:
        return None
    min_size, max_size, (char,) = value
    body = _single_char_text(char)
    if body is None:
        return None
    return CharacterRules(
        required=tuple(required),
        forbidden=tuple(forbidden),
        body=body,
        min_size=min_size,
        max_size=None if max_size == MAXREPEAT else max_size,
    )
