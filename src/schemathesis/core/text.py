from __future__ import annotations

import base64
import difflib
import re
from collections.abc import Iterable
from functools import lru_cache

# Characters XML 1.0 forbids even as character references, except surrogates, which no text encoding can hold.
XML_FORBIDDEN_CHARACTERS = "".join(map(chr, (*range(0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0xFFFE, 0xFFFF)))
XML_FORBIDDEN_CHARACTERS_RE = re.compile(f"[{XML_FORBIDDEN_CHARACTERS}\ud800-\udfff]")


@lru_cache(maxsize=2048)
def to_pascal_case(text: str) -> str:
    if "_" in text or "-" in text:
        parts = text.replace("-", "_").split("_")
        return "".join(word.capitalize() for word in parts if word)
    return text[0].upper() + text[1:] if text else text


@lru_cache(maxsize=2048)
def to_snake_case(text: str) -> str:
    text = text.replace("-", "_")
    result = []
    for i, char in enumerate(text):
        if i > 0 and char.isupper():
            result.append("_")
        result.append(char.lower())
    return "".join(result)


def base64_text(value: bytes) -> str:
    return base64.b64encode(value).decode()


def find_closest_match(value: str, candidates: Iterable[str]) -> str | None:
    """The candidate a misspelled value most likely refers to."""
    matches = difflib.get_close_matches(value, list(candidates), n=1)
    return matches[0] if matches else None
