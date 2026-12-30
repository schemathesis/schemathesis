"""Other ways to write the text of a message, which mean the same to every XML parser."""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import cache
from typing import TYPE_CHECKING
from xml.sax.saxutils import unescape

from hypothesis import strategies as st

from schemathesis.specs.soap.rare_values import RarelyFrom
from schemathesis.transport.serialization import escape_xml

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

# Written envelopes have no `>` in attribute values.
_TEXT = re.compile(r"(?<=>)[^<]+(?=<)")
_ENTITIES = {"&quot;": '"', "&apos;": "'", "&#13;": "\r"}


def _cdata(text: str) -> str:
    # Parsers read a carriage return in a section as a line feed.
    if "\r" in text:
        return escape_xml(text)
    return f"<![CDATA[{text.replace(']]>', ']]]]><![CDATA[>')}]]>"


def _cdata_after_text(text: str) -> str:
    middle = len(text) // 2
    return escape_xml(text[:middle]) + _cdata(text[middle:])


def _comment(text: str) -> str:
    middle = len(text) // 2
    return f"{escape_xml(text[:middle])}<!-- -->{escape_xml(text[middle:])}"


def _character_references(text: str) -> str:
    return "".join(f"&#{ord(character)};" for character in text)


# What tells a message in each form from the usual one.
FORM_DESCRIPTIONS = {
    "cdata": "text in CDATA sections",
    "cdata-after-text": "text that ends with a CDATA section",
    "comment": "comments inside text",
    "character-references": "text written as character references",
}
_FORMS: dict[str, Callable[[str], str]] = {
    "cdata": _cdata,
    "cdata-after-text": _cdata_after_text,
    "comment": _comment,
    "character-references": _character_references,
}


@cache
def text_forms() -> SearchStrategy[str | None]:
    """Names of forms for a small share of messages, and `None` for the others."""
    return RarelyFrom(st.sampled_from(list(_FORMS)), st.none())


def write_text_as(form: str, xml: str) -> str:
    """The same elements with their text in another form."""
    write = _FORMS[form]
    return _TEXT.sub(lambda match: write(unescape(match[0], _ENTITIES)), xml)
