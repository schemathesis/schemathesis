"""XML Schema classes whose verdicts about values follow the specification."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from xml.etree.ElementTree import Element

import xmlschema
from xmlschema.validators import (
    XMLSchemaValidationError,
    XsdBuilders,
    XsdFacet,
    XsdMaxExclusiveFacet,
    XsdMaxInclusiveFacet,
    XsdMinExclusiveFacet,
    XsdMinInclusiveFacet,
    XsdPatternFacets,
)
from xmlschema.validators.helpers import decimal_validator

# Escapes that the schema library reads as Python does, unless they are in a character class.
_PYTHON_ESCAPES = (r"\w", r"\W", r"\s", r"\S")
_PATTERN_TOKENS = re.compile(r"\\.|[\[\]]", re.DOTALL)


class PatternFacets(XsdPatternFacets):
    __slots__ = ()

    def as_written(self) -> list[str]:
        """Python expressions that keep the escapes of the patterns which Python reads differently."""
        return [super(PatternFacets, self)._parse_value(node).pattern for node in self]

    def _parse_value(self, elem: Element) -> re.Pattern[str]:
        # The first call reports errors in the pattern as the document has it.
        expression = super()._parse_value(elem)
        pattern = elem.get("value", "")
        enclosed = _enclose_escapes(pattern)
        return expression if enclosed == pattern else super()._parse_value(Element(elem.tag, value=enclosed))


def _enclose_escapes(pattern: str) -> str:
    """The pattern with escapes that Python reads differently moved into character classes."""
    depth = 0

    def enclose(token: re.Match[str]) -> str:
        nonlocal depth
        depth += {"[": 1, "]": -1}.get(token[0], 0)
        return f"[{token[0]}]" if depth == 0 and token[0] in _PYTHON_ESCAPES else token[0]

    return _PATTERN_TOKENS.sub(enclose, pattern)


class _LimitFacet(XsdFacet):
    __slots__ = ()

    def _parse_value(self, elem: Element) -> None:
        super()._parse_value(elem)
        if not _is_comparable(self.value):
            self.value = None

    def __call__(self, value: Any) -> None:
        # `NaN` compares with nothing, so no limit allows it.
        if value != value:
            raise XMLSchemaValidationError(self, value, "`NaN` is outside of every limit")
        if self.value is not None and _is_comparable(value):
            super().__call__(value)


class _MinInclusiveFacet(_LimitFacet, XsdMinInclusiveFacet):
    __slots__ = ()


class _MinExclusiveFacet(_LimitFacet, XsdMinExclusiveFacet):
    __slots__ = ()


class _MaxInclusiveFacet(_LimitFacet, XsdMaxInclusiveFacet):
    __slots__ = ()


class _MaxExclusiveFacet(_LimitFacet, XsdMaxExclusiveFacet):
    __slots__ = ()


def _is_comparable(value: Any) -> bool:
    """Whether the schema library can compare the value with others of its type."""
    try:
        value < value  # noqa: B015
    except OverflowError:
        return False
    # Values that the library cannot hold stay text.
    return not isinstance(value, str)


def _correct_builtin(definition: dict[str, Any]) -> dict[str, Any]:
    """Definition of a built-in type that takes every valid value."""
    corrected = dict(definition)
    # `decimal_validator` refuses values that a 64-bit float cannot hold. The text of a decimal is checked before it.
    if decimal_validator in definition.get("facets", ()):
        corrected["facets"] = [facet for facet in definition["facets"] if facet is not decimal_validator]
    if "to_python" in definition:
        corrected["to_python"] = _reader(definition["to_python"])
    return corrected


def _reader(read: Callable[[str], object]) -> Callable[[str], object]:
    """Reader that keeps the text of a valid value which the schema library cannot hold."""

    def read_value(text: str) -> object:
        try:
            return read(text)
        except OverflowError:
            return text

    return read_value


class _Builders(XsdBuilders):
    def __init__(self) -> None:
        super().__init__(
            None, PatternFacets, _MinInclusiveFacet, _MinExclusiveFacet, _MaxInclusiveFacet, _MaxExclusiveFacet
        )

    def __set_name__(self, cls: type[xmlschema.XMLSchemaBase], name: str) -> None:
        super().__set_name__(cls, name)
        self.builtins = tuple(_correct_builtin(definition) for definition in self.builtins)


# Built-in types belong to the schema of XML Schema itself, so each class has its own instead of the shared one.
class XMLSchema10(xmlschema.XMLSchema10):
    META_SCHEMA = xmlschema.XMLSchema10.META_SCHEMA
    BASE_SCHEMAS = xmlschema.XMLSchema10.BASE_SCHEMAS
    builders = _Builders()


class XMLSchema11(xmlschema.XMLSchema11):
    META_SCHEMA = xmlschema.XMLSchema11.META_SCHEMA
    BASE_SCHEMAS = xmlschema.XMLSchema11.BASE_SCHEMAS
    builders = _Builders()
