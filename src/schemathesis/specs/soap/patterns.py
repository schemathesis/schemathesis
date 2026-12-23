"""Translation of XML Schema regular expressions into the dialect JSON Schema patterns use."""

from __future__ import annotations

from schemathesis.specs.soap.wsdl import UnsupportedMessage

# Translations of multi-character escapes outside a character class. Each matches no more than the XML Schema escape,
# and nothing an engine with either Unicode or ASCII classes would read differently.
_ESCAPES = {
    "d": r"\p{Nd}",
    "D": r"[^\p{Nd}]",
    "s": r"[ \t\n\r]",
    "S": r"[^ \t\n\r]",
    "w": "[A-Za-z0-9]",
    "W": r"""[ !"#%&'()*,./:;?@\-]""",
    "i": "[A-Za-z_:]",
    "c": r"[A-Za-z0-9._:\-]",
}
# The same inside a character class. Negated escapes have no form there.
_CLASS_ESCAPES = {
    "d": r"\p{Nd}",
    "s": r" \t\n\r",
    "w": "A-Za-z0-9",
    "i": "A-Za-z_:",
    "c": r"A-Za-z0-9._:\-",
}
# Escapes translated to fewer characters than they match, which a negated class would turn into more.
_NARROWED = frozenset("wic")
_BLOCKS = {"IsBasicLatin": r"\u0000-\u007F"}


def translate(alternatives: list[str]) -> str:
    """An anchored pattern that matches only values one of the XML Schema patterns matches in full."""
    return f"^(?:{'|'.join(_translate(pattern) for pattern in alternatives)})$"


def _translate(pattern: str) -> str:
    output: list[str] = []
    index = 0
    in_class = False
    negated = False
    # Whether a hyphen here cannot begin a range.
    after_class_escape = False
    while index < len(pattern):
        character = pattern[index]
        index += 1
        is_literal_hyphen = after_class_escape and character == "-"
        after_class_escape = False
        if is_literal_hyphen:
            output.append(r"\-")
        elif character == "\\":
            escape = pattern[index]
            index += 1
            if escape in "pP":
                end = pattern.find("}", index)
                name = pattern[index + 1 : end]
                index = end + 1
                if not name.startswith("Is"):
                    output.append(f"\\{escape}{{{name}}}")
                elif escape == "p" and name in _BLOCKS and not (in_class and negated):
                    output.append(_BLOCKS[name] if in_class else f"[{_BLOCKS[name]}]")
                else:
                    raise UnsupportedMessage(f"pattern with the Unicode block escape `\\{escape}{{{name}}}`")
            elif in_class and escape in _CLASS_ESCAPES and not (negated and escape in _NARROWED):
                output.append(_CLASS_ESCAPES[escape])
                after_class_escape = True
            elif not in_class and escape in _ESCAPES:
                output.append(_ESCAPES[escape])
            elif escape in "dDsSwWiIcC":
                raise UnsupportedMessage(f"pattern with `\\{escape}` in this position")
            else:
                output.append(f"\\{escape}")
        elif in_class:
            if character == "[":
                raise UnsupportedMessage("pattern with character class subtraction")
            if character == "]":
                in_class = False
            # Doubled, these are set operators in some engines.
            output.append(f"\\{character}" if character in "&~" else character)
        elif character == "[":
            in_class = True
            negated = pattern.startswith("^", index)
            output.append("[")
            if negated:
                output.append("^")
                index += 1
        elif character in "^$":
            # Ordinary characters in XML Schema, anchors elsewhere.
            output.append(f"\\{character}")
        else:
            output.append(character)
    return "".join(output)
