"""JSON Schemas for the values of XML Schema simple types."""

from __future__ import annotations

import math
import re
import sys
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

import jsonschema_rs
from xmlschema.validators import XsdAtomic, XsdComplexType, XsdList, XsdSimpleType, XsdUnion

from schemathesis.specs.soap import formats
from schemathesis.specs.soap.wsdl import XSD, UnsupportedMessage, local_name

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from xmlschema.validators import XsdPatternFacets

    from schemathesis.core.jsonschema.types import JsonSchemaObject

_LIMITS = frozenset({"minInclusive", "minExclusive", "maxInclusive", "maxExclusive"})
_DIGITS = frozenset({"totalDigits", "fractionDigits"})
_LENGTHS = frozenset({"length", "minLength", "maxLength"})
_TEXT = _LENGTHS | {"pattern"}
# Restrictions that generated values follow, by the built-in type they are on or the primitive type it comes from.
_SUPPORTED_FACETS = {
    "decimal": _LIMITS | _DIGITS,
    "float": _LIMITS,
    "double": _LIMITS,
    "string": _TEXT,
    "anyURI": _TEXT,
    "QName": _TEXT,
    "hexBinary": _LENGTHS,
    "ID": frozenset(),
    "IDREF": frozenset(),
    "ENTITY": frozenset(),
}
# Types whose values are unique or refer to other parts of the document, so a listed value is not valid everywhere.
_CONTEXTUAL_TYPES = frozenset({"ID", "IDREF", "ENTITY", "QName", "NOTATION"})
# Types that accept any name, which must then be unique or have a target.
_TYPES_OF_NAMES = frozenset({"ID", "IDREF", "ENTITY"})
_NOT_WHITESPACE = r"[^\s\u0085]"
# Values without leading, trailing or repeated whitespace, which the receiver would otherwise remove.
_COLLAPSED_PATTERN = f"^(?:{_NOT_WHITESPACE}+(?: {_NOT_WHITESPACE}+)*)?$"
# The schema library ends patterns with it for Python, where `$` alone also matches before a trailing line feed.
_LINE_END = r"(?!\n\Z)"
# Escapes that regular expression engines read differently, as characters that all of them agree on.
_ESCAPES = {
    r"\w": "[A-Za-z0-9]",
    r"\W": r"""[ !"#%&'()*,./:;?@\-]""",
    r"\D": r"[^\p{Nd}]",
    r"\S": _NOT_WHITESPACE,
}
# Decimal digits a 64-bit float always keeps.
_FLOAT_DIGITS = 15
# Fraction digits of generated decimals, unless the limits of a type need more.
_FRACTION_DIGITS = 6
# Python refuses to write integers with more digits.
_MOST_DIGITS = sys.int_info.default_max_str_digits
_FLOAT_LIMIT = 3.4028234e38
# Valid values of enumerations, which operations share and which are slow to check.
_ENUMERATIONS: WeakKeyDictionary[XsdSimpleType, list[str]] = WeakKeyDictionary()


def simple_type(type_: XsdSimpleType) -> JsonSchemaObject:
    """Schema of the values of a type; raises `UnsupportedMessage`."""
    facets = _facets(type_)
    if "enumeration" in facets:
        return _enumeration(type_)
    items = item_type(type_)
    if items is not None:
        return _list(type_, items, facets)
    if type_.is_union():
        return _union(type_, facets)
    builtin = _builtin_name(type_)
    primitive = local_name(type_.primitive_type.name or "") if isinstance(type_, XsdAtomic) else builtin
    # Limits that allow both ends of the generated durations allow the rest of them.
    if builtin == "duration" and all(type_.is_valid(value) for value in formats.DURATION_LIMITS):
        return _duration(facets)
    _refuse_other(
        facets, _SUPPORTED_FACETS.get(builtin, _SUPPORTED_FACETS.get(primitive, frozenset())), f"`xs:{builtin}`"
    )
    if builtin == "boolean":
        return {"type": "boolean"}
    if primitive in ("decimal", "float", "double"):
        return _number(type_, primitive, facets)
    if primitive == "hexBinary" and _LENGTHS & facets.keys():
        low, high = _length_limits(facets)
        # A byte is two characters.
        schema: JsonSchemaObject = {"type": "string", "pattern": "^(?:[0-9A-F]{2})*$", "minLength": 2 * low}
        if high is not None:
            schema["maxLength"] = 2 * high
        return schema
    return _string(type_, builtin, facets)


def fixed_text(type_: XsdSimpleType, text: str) -> JsonSchemaObject:
    """Schema of the only text that a declaration allows; raises `UnsupportedMessage`."""
    name = _contextual_type(type_, text)
    if name is not None:
        raise UnsupportedMessage(f"fixed value of `xs:{name}`")
    return {"const": text}


def _contextual_type(type_: XsdSimpleType, text: str) -> str | None:
    """Name of the type that makes `text` depend on the rest of the document, if it does."""
    items = item_type(type_)
    if items is not None:
        names = (_contextual_type(items, item) for item in text.split())
    elif type_.is_union():
        members = _member_types(type_)
        # The first type that accepts the text decides what it means. None accepts a name with an undeclared prefix.
        accepting = next((member for member in members if member.is_valid(text)), None)
        names = (_contextual_type(member, text) for member in (members if accepting is None else [accepting]))
    else:
        builtin = _builtin_name(type_)
        return builtin if builtin in _CONTEXTUAL_TYPES else None
    return next((name for name in names if name is not None), None)


def item_type(type_: XsdSimpleType) -> XsdSimpleType | None:
    """Type of the items of a list type, which a restriction has from its base; `None` for other types."""
    # `is_list()` is also true for a union if all its members are lists.
    return next((ancestor.item_type for ancestor in _chain(type_) if isinstance(ancestor, XsdList)), None)


def _member_types(type_: XsdSimpleType) -> list[XsdSimpleType]:
    """Member types of a union type, which a restriction has from its base."""
    return next(ancestor.member_types for ancestor in _chain(type_) if isinstance(ancestor, XsdUnion))


def _chain(type_: XsdSimpleType) -> Iterator[XsdSimpleType]:
    """The type and the types it restricts, the most derived first."""
    current: XsdSimpleType | None = type_
    while current is not None:
        yield current
        base = current.base_type
        # A restriction in simple content has a complex type as its base.
        content = base.content if isinstance(base, XsdComplexType) else base
        current = content if isinstance(content, XsdSimpleType) else None


def _facets(type_: XsdSimpleType) -> dict[str, list[Any]]:
    """Restrictions of the type and the types it restricts, by name."""
    collected: dict[str, list[Any]] = {}
    for ancestor in _chain(type_):
        is_builtin = ancestor.name is not None and ancestor.name.startswith(XSD)
        for name, facet in ancestor.facets.items():
            key = local_name(name or "")
            # Generators of built-in types follow their other restrictions.
            if key != "whiteSpace" and (not is_builtin or key in _LIMITS | _LENGTHS):
                collected.setdefault(key, []).append(facet)
    return collected


def _refuse_other(facets: dict[str, list[Any]], supported: frozenset[str], kind: str) -> None:
    for name in facets:
        if name not in supported:
            raise UnsupportedMessage(f"`{name}` on {kind}")


def _builtin_name(type_: XsdSimpleType) -> str:
    names = (ancestor.name for ancestor in _chain(type_))
    return next(local_name(name) for name in names if name is not None and name.startswith(XSD))


def _enumeration(type_: XsdSimpleType) -> JsonSchemaObject:
    """Values of the most derived type that lists them, as written in the schema, that its other limits allow."""
    values = _ENUMERATIONS.get(type_)
    if values is None:
        listing = next(ancestor for ancestor in _chain(type_) if f"{XSD}enumeration" in ancestor.facets).elem
        assert listing is not None
        listed = [node.get("value", "") for node in listing.iter(f"{XSD}enumeration")]
        contextual = {value: name for value in listed if (name := _contextual_type(type_, value)) is not None}
        values = [value for value in listed if value not in contextual and type_.is_valid(value)]
        if not values and contextual:
            raise UnsupportedMessage(f"`enumeration` on `xs:{next(iter(contextual.values()))}`")
        _ENUMERATIONS[type_] = values
    if not values:
        raise UnsupportedMessage("enumeration without a valid value")
    return {"enum": list(values)}


def _length_limits(facets: dict[str, list[Any]]) -> tuple[int, int | None]:
    low = max((facet.value for name in ("length", "minLength") for facet in facets.get(name, ())), default=0)
    high = min((facet.value for name in ("length", "maxLength") for facet in facets.get(name, ())), default=None)
    return low, high


def _string(type_: XsdSimpleType, builtin: str, facets: dict[str, list[Any]]) -> JsonSchemaObject:
    schema: JsonSchemaObject = {"type": "string"}
    low, high = _length_limits(facets)
    if high == 0 and not type_.is_valid(""):
        raise UnsupportedMessage("length limits without a valid value")
    if low:
        schema["minLength"] = low
    if high is not None:
        schema["maxLength"] = high
    if type_.white_space != "preserve" and builtin in ("string", "normalizedString"):
        builtin = "token"
    # A value matches one pattern of each type in the chain.
    patterns = [_pattern(facet) for facet in facets.get("pattern", ())]
    # The generator for languages takes length limits, so it needs the pattern only next to other patterns.
    if facets and builtin in formats.LEXICAL_PATTERNS and (patterns or builtin != "language"):
        patterns.append(formats.LEXICAL_PATTERNS[builtin])
    elif patterns and type_.white_space != "preserve":
        patterns.append(_COLLAPSED_PATTERN)
    if patterns:
        schema["allOf"] = [{"pattern": pattern} for pattern in patterns]
    elif builtin != "string":
        format_name = formats.name_for(builtin)
        if format_name is None:
            raise UnsupportedMessage(f"`xs:{builtin}`")
        schema["format"] = format_name
    return schema


def _duration(facets: dict[str, list[Any]]) -> JsonSchemaObject:
    """Durations that match the declared patterns; the limits are not a part of the schema."""
    _refuse_other(facets, _LIMITS | {"pattern"}, "`xs:duration`")
    schema: JsonSchemaObject = {"type": "string", "format": formats.name_for("duration")}
    if "pattern" in facets:
        schema["allOf"] = [{"pattern": _pattern(facet)} for facet in facets["pattern"]]
    return schema


def _pattern(facet: XsdPatternFacets) -> str:
    source = "|".join(pattern.pattern.removesuffix(_LINE_END) for pattern in facet.patterns)
    return re.sub(r"\\.", lambda escape: _ESCAPES.get(escape[0], escape[0]), source)


def _list(type_: XsdSimpleType, items: XsdSimpleType, facets: dict[str, list[Any]]) -> JsonSchemaObject:
    _refuse_other(facets, _LENGTHS, "a list type")
    low, high = _length_limits(facets)
    schema: JsonSchemaObject = {"type": "array", "items": _without_whitespace(simple_type(items))}
    if low:
        schema["minItems"] = low
    if high is not None:
        schema["maxItems"] = high
    return schema


def _without_whitespace(schema: JsonSchemaObject) -> JsonSchemaObject:
    """Schema of the values that stay one item in a list, where whitespace separates them."""
    if "anyOf" in schema:
        return {"anyOf": [_without_whitespace(member) for member in schema["anyOf"]]}
    if "enum" in schema:
        values = [value for value in schema["enum"] if value.split() == [value]]
        if not values:
            raise UnsupportedMessage("list of values with whitespace")
        return {"enum": values}
    if schema["type"] != "string":
        return schema
    if "allOf" not in schema and "pattern" not in schema and schema.get("format") in (None, formats.TOKEN):
        limits = {name: value for name, value in schema.items() if name != "format"}
        return {**limits, "pattern": formats.LEXICAL_PATTERNS["NMTOKEN"]}
    return {**schema, "allOf": [*schema.get("allOf", []), {"pattern": f"^{_NOT_WHITESPACE}+$"}]}


def _union(type_: XsdSimpleType, facets: dict[str, list[Any]]) -> JsonSchemaObject:
    _refuse_other(facets, frozenset(), "a union type")
    members = []
    failure: UnsupportedMessage | None = None
    takes_names = False
    for member in _member_types(type_):
        try:
            schema: JsonSchemaObject | None = simple_type(member)
        except UnsupportedMessage as exc:
            schema, failure = None, exc
        # The first type that accepts a value decides what it means.
        if schema is not None and takes_names:
            schema = _without_names(schema)
        if schema is not None:
            members.append(schema)
        takes_names = takes_names or _takes_names(member)
    if failure is not None and not members:
        raise failure
    return {"anyOf": members}


def _takes_names(type_: XsdSimpleType) -> bool:
    items = item_type(type_)
    if items is not None:
        return _takes_names(items)
    if type_.is_union():
        return any(_takes_names(member) for member in _member_types(type_))
    return _builtin_name(type_) in _TYPES_OF_NAMES


def _without_names(schema: JsonSchemaObject) -> JsonSchemaObject | None:
    """Schema of the values that cannot be identifiers or references, `None` if there are none."""
    if "anyOf" in schema:
        members = [member for item in schema["anyOf"] if (member := _without_names(item)) is not None]
        return {"anyOf": members} if members else None
    if "enum" in schema:
        values = [value for value in schema["enum"] if re.match(formats.NAMES, value) is None]
        return {"enum": values} if values else None
    if schema["type"] == "array":
        items = _without_names(schema["items"])
        return None if items is None else {**schema, "items": items}
    if schema["type"] != "string":
        # `true` and `false` are names, numbers are not.
        return None if schema["type"] == "boolean" else schema
    others = {**schema, "not": {"pattern": formats.NAMES}}
    is_impossible = jsonschema_rs.canonicalize(others).satisfiability() is jsonschema_rs.canonical.Satisfiability.NO
    return None if is_impossible or schema.get("format") in formats.FORMATS_OF_NAMES else others


def _number(type_: XsdSimpleType, primitive: str, facets: dict[str, list[Any]]) -> JsonSchemaObject:
    if primitive != "decimal":
        schema = _range(facets, lambda value, _: float(value))
        if primitive == "float":
            schema["minimum"] = max(schema.get("minimum", -_FLOAT_LIMIT), -_FLOAT_LIMIT)
            schema["maximum"] = min(schema.get("maximum", _FLOAT_LIMIT), _FLOAT_LIMIT)
        # Every limit excludes `NaN`, as it compares with nothing. The schema library accepts it.
        candidates = ("INF", "-INF") if _LIMITS & facets.keys() else ("INF", "-INF", "NaN")
        not_finite = [value for value in candidates if type_.is_valid(value)]
        if not not_finite:
            return schema
        pattern = f"^(?:{'|'.join(not_finite)})$"
        return {"anyOf": [schema, {"type": "string", "format": formats.NOT_FINITE, "pattern": pattern}]}
    total_digits = min(
        (facet.value for facet in facets.get("totalDigits", ()) if facet.value < _MOST_DIGITS), default=None
    )
    fraction_digits = min((facet.value for facet in facets.get("fractionDigits", ())), default=total_digits)
    if any(ancestor.name == f"{XSD}integer" for ancestor in _chain(type_)):
        fraction_digits = 0
    if fraction_digits is None:
        return _range(facets, _written_float)
    limits = (f"{Decimal(facet.value):f}" for name in _LIMITS & facets.keys() for facet in facets[name])
    # Between two different limits, there is a value with one digit more than they have.
    enough = 1 + max((len(limit.partition(".")[2]) for limit in limits), default=0)
    # The more digits a value has after the point, the smaller it is, so one number of them does not reach all values.
    branches = {
        digits: branch
        for digits in range(min(fraction_digits, max(enough, _FRACTION_DIGITS)) + 1)
        if (branch := _with_digits(digits, total_digits, facets)) is not None
    }
    if not branches:
        raise UnsupportedMessage("number limits without a valid value")
    fewest = min(branches)
    most = max((digits for digits in branches if digits <= _FRACTION_DIGITS), default=fewest)
    return branches[fewest] if fewest == most else {"anyOf": [branches[fewest], branches[most]]}


def _range(facets: dict[str, list[Any]], convert: Callable[[Any, float], float]) -> JsonSchemaObject:
    """Numbers within the limits; `convert` gets each limit and the direction in which it allows values."""
    schema: JsonSchemaObject = {"type": "number"}
    for name, keyword, strictest, direction in (
        ("minInclusive", "minimum", max, math.inf),
        ("minExclusive", "exclusiveMinimum", max, math.inf),
        ("maxInclusive", "maximum", min, -math.inf),
        ("maxExclusive", "exclusiveMaximum", min, -math.inf),
    ):
        if name in facets:
            limit = strictest(facet.value for facet in facets[name])
            if not math.isinf(limit):
                schema[keyword] = convert(limit, direction)
    return schema


def _written_float(limit: Decimal, direction: float) -> float:
    """The float nearest to a limit that is within it when written as text."""
    result = float(limit)
    written = Decimal(repr(result))
    if (direction > 0 and written < limit) or (direction < 0 and written > limit):
        return math.nextafter(result, direction)
    return result


def _with_digits(
    fraction_digits: int, total_digits: int | None, facets: dict[str, list[Any]]
) -> JsonSchemaObject | None:
    """Numbers with up to `fraction_digits` digits after the point, unless the limits allow none."""
    if fraction_digits:
        total_digits = _FLOAT_DIGITS if total_digits is None else min(total_digits, _FLOAT_DIGITS)
    # Limits in units of the last digit.
    lowest, highest = [], []
    if total_digits is not None:
        lowest.append(1 - 10**total_digits)
        highest.append(10**total_digits - 1)
    for name in _LIMITS & facets.keys():
        for facet in facets[name]:
            limit = Fraction(facet.value) * 10**fraction_digits
            if name == "minInclusive":
                lowest.append(math.ceil(limit))
            elif name == "minExclusive":
                lowest.append(math.floor(limit) + 1)
            elif name == "maxInclusive":
                highest.append(math.floor(limit))
            else:
                highest.append(math.ceil(limit) - 1)
    if lowest and highest and max(lowest) > min(highest):
        return None
    schema: JsonSchemaObject = {"type": "integer"}
    if fraction_digits:
        schema = {"type": "number", "multipleOf": float(Decimal(1).scaleb(-fraction_digits))}
    for keyword, limits, strictest in (("minimum", lowest, max), ("maximum", highest, min)):
        if limits:
            limit = strictest(limits)
            schema[keyword] = float(Decimal(limit).scaleb(-fraction_digits)) if fraction_digits else limit
    return schema
