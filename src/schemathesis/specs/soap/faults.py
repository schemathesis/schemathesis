"""SOAP faults and what they say about who is responsible for the error."""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from schemathesis.specs.soap.envelope import ENVELOPE_NAMESPACES
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

# Codes some servers write in place of the standard ones, with their namespace.
DISPATCHER_NAMESPACE = "http://schemas.microsoft.com/net/2005/12/windowscommunicationfoundation/dispatcher"
# Reason some toolkits give, with the code for server errors, when they cannot read a value in the request.
_UNREADABLE_VALUE = "SOAP-ERROR: Encoding: Violation of encoding rules"
# Parts of a reason that change from one response to another.
_VARIABLE_PARTS = re.compile(r"""0x[0-9a-fA-F]+|\d+|'[^']*'|"[^"]*"|`[^`]*`""")
_MAX_REASON_LENGTH = 80


class FaultKind(enum.Enum):
    # The service refused the request.
    REJECTION = enum.auto()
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
    # Namespace of the first code.
    namespace: str
    # Local name of the code, then of its subcodes.
    codes: list[str]
    reason: str
    # Elements in the detail.
    detail: list[Element]

    @property
    def kind(self) -> FaultKind:
        if self.reason == _UNREADABLE_VALUE:
            return FaultKind.REJECTION
        return _CODES.get(self.namespace, {}).get(self.codes[0], FaultKind.UNKNOWN)

    @property
    def code(self) -> str:
        return "/".join(self.codes)

    @property
    def origin(self) -> str:
        """What tells this fault apart from other faults of the same operation."""
        if self.detail:
            return f"{self.code} [{', '.join(local_name(element.tag) for element in self.detail)}]"
        # Values echoed from the request would make every response a different fault.
        return f"{self.code}: {_VARIABLE_PARTS.sub('?', self.reason)[:_MAX_REASON_LENGTH]}"
