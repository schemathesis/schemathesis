"""Error texts of the XML Schema library, written for readers of the WSDL."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal

from elementpath import datatypes

# Names from the WSDL and values from messages. They stay as they are, whatever they look like.
_QUOTED = r"""(?<!\w)(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
_NAME = re.compile(r"(?:name|ref)='([^']*)'")
_MODEL = re.compile(r"model='(\w+)'")
_KINDS = {"Element": "element", "Key": "key", "Unique": "key"}


def in_plain_words(text: str) -> str:
    """Replace Python objects with names from the WSDL and values written as in XML."""
    for pattern, replacement in _REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return text


def _outside_quotes(
    pattern: str, replacement: str | Callable[[re.Match[str]], str]
) -> tuple[re.Pattern[str], Callable[[re.Match[str]], str]]:
    def replace(match: re.Match[str]) -> str:
        if match["found"] is None:
            return match[0]
        if isinstance(replacement, str):
            return match.expand(replacement)
        try:
            return replacement(match)
        # Documentation in the WSDL can have a text that only looks like a date or a duration.
        except (OverflowError, TypeError, ValueError):
            return match[0]

    return re.compile(f"{_QUOTED}|(?P<found>{pattern})"), replace


def _write_declaration(match: re.Match[str]) -> str:
    if match["kind"] == "Group" and (model := _MODEL.search(match["content"])):
        return f"`xs:{model[1]}`"
    if match["kind"] == "AnyElement":
        return "`xs:any`"
    kind = _KINDS.get(match["kind"], "type")
    name = _NAME.match(match["content"])
    return f"{kind} `{name[1]}`" if name else f"an unnamed {kind}"


def _write_date(match: re.Match[str]) -> str:
    numbers = [int(number) for number in match["numbers"].split(", ")]
    if match["microsecond"] is not None:
        numbers.append(int(match["microsecond"]))
    zone = {}
    if match["offset"] is not None:
        zone["tzinfo"] = datatypes.Timezone(timedelta(days=int(match["days"] or 0), seconds=int(match["offset"])))
    return str(getattr(datatypes, match["type"])(*numbers, **zone))


def _write_duration(match: re.Match[str]) -> str:
    return str(datatypes.Duration(months=int(match["months"] or 0), seconds=Decimal(match["seconds"] or 0)))


_REPLACEMENTS = [
    _outside_quotes(r" (?:for|with) <[\w.]+ \w+ at 0x\w+>", ""),
    _outside_quotes(r"<Element '(?:\{[^}]*\})?(?P<name>[^']*)' at 0x\w+>", r"element `\g<name>`"),
    _outside_quotes(r"<class '(?:\w+\.)*(?P<name>\w+)'>", r"\g<name>"),
    _outside_quotes(r"\b(?:an )?Xsd(?:Field)?Selector\b(?:\([^()]*\))?", "a key"),
    # Unnamed types have other declarations inside.
    _outside_quotes(
        r"\bXsd(?:11)?(?P<kind>[A-Z]\w+)\((?P<content>(?:[^()]|\((?:[^()]|\([^()]*\))*\))*)\)", _write_declaration
    ),
    _outside_quotes(r"\b(?:Decimal|HexBinary|Base64Binary)\(b?'(?P<value>[^']*)'\)", r"\g<value>"),
    _outside_quotes(
        r"\b(?P<type>(?:Date(?:Time)?|GregorianYear(?:Month)?)(?:10)?|DateTimeStamp|Time|Gregorian(?:Day|Month(?:Day)?))"
        r"\((?P<numbers>-?\d{1,9}(?:, \d{1,2}){0,5})(?:\.(?P<microsecond>\d{6}))?"
        r"(?:, tzinfo=Timezone\(datetime\.timedelta\((?:days=(?P<days>-1), )?(?:seconds=)?(?P<offset>\d{1,5})\)\))?\)",
        _write_date,
    ),
    _outside_quotes(
        r"\b(?:DayTime|YearMonth)?Duration"
        r"\((?:months=(?P<months>-?\d{1,20}))?(?:, )?(?:seconds=(?P<seconds>-?\d{1,20}(?:\.\d{1,20})?))?\)",
        _write_duration,
    ),
    # Longer values do not fit into messages.
    _outside_quotes(r"(?<=value )\((?P<values>.{0,200}?),?\) (?=for )", r"\g<values> "),
    # The library names the kind of a declaration before some of them.
    _outside_quotes(r"\b(?:(?P<kind>element|type) (?=(?P=kind) `)|particle (?=element `|`xs:))", ""),
    _outside_quotes(r"invalid literal for int\(\) with base 10:", "invalid value"),
    _outside_quotes(r"Invalid datetime string (?P<value>'[^']*') for \w+", r"invalid value \g<value>"),
]
