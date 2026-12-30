"""SOAP faults and what they say about who is responsible for the error."""

from __future__ import annotations

import enum
import html
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from schemathesis.specs.soap.envelope import ENVELOPE_NAMESPACES
from schemathesis.specs.soap.security import WSSE_NAMESPACE
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from collections.abc import Iterable, Set
    from xml.etree.ElementTree import Element

# Codes some servers write in place of the standard ones, with their namespace.
DISPATCHER_NAMESPACE = "http://schemas.microsoft.com/net/2005/12/windowscommunicationfoundation/dispatcher"
# Some toolkits hide the standard code of a refused login behind this one.
_HIDDEN_LOGIN_ERROR = ("http://ws.apache.org/wss4j", "SecurityError")
# Reason some toolkits give, with the code for server errors, when they cannot read a value in the request.
_UNREADABLE_VALUE = "SOAP-ERROR: Encoding: Violation of encoding rules"
# MySQL and MariaDB: the character set of the database does not have the text, which is the same defect in every column.
_UNSTORABLE_TEXT = re.compile(r"(Incorrect string value): '.{0,200}?' for column [\w.`']+", re.DOTALL)
# Escaped characters. Only the case of `U` tells eight digits from four digits and a word, as in `\u000abad`.
_ESCAPES = re.compile(r"\\U00[0-9a-fA-F]{6}|(?i:\\x[0-9a-f]{2}|\\u[0-9a-f]{4}|\\[xu]\{[0-9a-f]+\})|\\[nrt]")
_NOT_ASCII = re.compile(r"[^\x00-\x7f]+")
# Words with their numbers, then words in other alphabets. An ASCII word ends at any other character, as servers often
# break these in the values they repeat.
_TOKENS = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*|[^\W\d_a-z]+")
# Shorter words are too common in requests to tell where they come from.
_MIN_WORD_LENGTH = 3
# Words that programs write for a value or in a date.
_VALUE_WORDS = frozenset(
    {"null", "nil", "none", "undefined", "true", "false", "nan", "inf", "infinity"}
    | {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
    | {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}
)
# Reasons can have a whole stack trace. Its start tells causes apart.
_MAX_CAUSE_LENGTH = 1000


class FaultKind(enum.Enum):
    # The service refused the request.
    REJECTION = enum.auto()
    # The service refused the login or its absence.
    UNAUTHENTICATED = enum.auto()
    # The service failed while processing the request.
    SERVER_ERROR = enum.auto()
    # The code does not say who is responsible.
    UNKNOWN = enum.auto()


_STANDARD_CODES = {
    "Client": FaultKind.REJECTION,
    "Sender": FaultKind.REJECTION,
    "VersionMismatch": FaultKind.REJECTION,
    "MustUnderstand": FaultKind.REJECTION,
    "DataEncodingUnknown": FaultKind.REJECTION,
    "Server": FaultKind.SERVER_ERROR,
    "Receiver": FaultKind.SERVER_ERROR,
}
_DISPATCHER_CODES = {
    "DeserializationFailed": FaultKind.REJECTION,
    "InternalServiceFault": FaultKind.SERVER_ERROR,
}
_CODES = {
    **dict.fromkeys(ENVELOPE_NAMESPACES.values(), _STANDARD_CODES),
    # Some servers write standard codes without a prefix.
    "": _STANDARD_CODES,
    DISPATCHER_NAMESPACE: _DISPATCHER_CODES,
}


@dataclass(slots=True)
class Fault:
    # Namespace of the code, then of its subcodes. SOAP 1.1 has one for all of them.
    namespaces: list[str]
    # Local name of the code, then of its subcodes.
    codes: list[str]
    reason: str
    # Elements in the detail.
    detail: list[Element]

    @property
    def kind(self) -> FaultKind:
        # Toolkits blame either side for it in the first code.
        if WSSE_NAMESPACE in self.namespaces or (self.namespaces[-1], self.codes[-1]) == _HIDDEN_LOGIN_ERROR:
            return FaultKind.UNAUTHENTICATED
        if self.reason == _UNREADABLE_VALUE:
            return FaultKind.REJECTION
        return _CODES.get(self.namespaces[0], {}).get(self.codes[0], FaultKind.UNKNOWN)

    @property
    def code(self) -> str:
        return "/".join(self.codes)

    def origin(self, sent: Iterable[str], listed: Set[str]) -> str:
        """What tells this fault apart from other faults of the same operation.

        It has the words of the reason that come neither from the values `sent` in the request nor from the `listed`
        ones the WSDL allows there, so a reason that repeats a value is the same for every request.
        """
        ignored = _VALUE_WORDS.union(*map(_words, listed))
        cause = _join(_UNSTORABLE_TEXT.sub(r"\1", html.unescape(self.reason)), ignored)
        # Servers can escape all characters that are not ASCII.
        written = {form for value in sent for form in (value, _NOT_ASCII.sub(" ", value))}
        # A value can be a part of a longer one.
        for value in sorted({_join(value, ignored) for value in written}, key=lambda value: (-len(value), value)):
            cause = cause.replace(value, "") if value else cause
        detail = f" [{', '.join(local_name(element.tag) for element in self.detail)}]" if self.detail else ""
        return f"{self.code}{detail}: {' '.join(cause.split())[:_MAX_CAUSE_LENGTH]}"


def _words(text: str) -> list[str]:
    """Words of a text in lower case, without anything that has a digit."""
    return [
        word
        for token in _TOKENS.findall(_ESCAPES.sub(" ", text).lower())
        if token.replace("-", "").isalpha()
        for word in token.split("-")
        if len(word) >= _MIN_WORD_LENGTH
    ]


def _join(text: str, ignored: Set[str]) -> str:
    # Spaces on both sides of every word keep a value from matching a part of a word.
    return "".join(f" {word} " for word in _words(text) if word not in ignored)
