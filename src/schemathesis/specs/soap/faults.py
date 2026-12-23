"""What a SOAP fault says about who is responsible for it."""

from __future__ import annotations

import enum
import re
from typing import TYPE_CHECKING

from schemathesis.specs.soap.envelope import VERSIONS
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from schemathesis.specs.soap.envelope import Fault


class FaultKind(enum.Enum):
    # The service refused the request.
    REJECTION = enum.auto()
    # The service failed while processing the request.
    SERVER_ERROR = enum.auto()
    # A code that does not say who is responsible.
    UNKNOWN = enum.auto()


_STANDARD = {
    "Client": FaultKind.REJECTION,
    "Sender": FaultKind.REJECTION,
    "VersionMismatch": FaultKind.REJECTION,
    "MustUnderstand": FaultKind.REJECTION,
    "DataEncodingUnknown": FaultKind.REJECTION,
    "Server": FaultKind.SERVER_ERROR,
    "Receiver": FaultKind.SERVER_ERROR,
}
# Codes some servers write in place of the standard ones in SOAP 1.1, with their namespaces.
_DISPATCHER = "http://schemas.microsoft.com/net/2005/12/windowscommunicationfoundation/dispatcher"
_VENDOR = {
    (_DISPATCHER, "DeserializationFailed"): FaultKind.REJECTION,
    (_DISPATCHER, "InternalServiceFault"): FaultKind.SERVER_ERROR,
}
# Parts of a fault reason that change from one request to another.
_VARIABLE = re.compile(r"""0x[0-9a-fA-F]+|\d+|'[^']*'|"[^"]*"|`[^`]*`""")
_MAX_REASON_LENGTH = 80


def classify(fault: Fault) -> FaultKind:
    # Some servers write standard codes without a prefix.
    if fault.code_namespace in VERSIONS or not fault.code_namespace:
        return _STANDARD.get(fault.code, FaultKind.UNKNOWN)
    return _VENDOR.get((fault.code_namespace, fault.code), FaultKind.UNKNOWN)


def origin(fault: Fault) -> str:
    """What tells this fault apart from other faults of the same operation."""
    code = "/".join([fault.code, *fault.subcodes])
    if fault.detail:
        return f"{code} [{', '.join(local_name(element.tag) for element in fault.detail)}]"
    # Values echoed from the request would make every response a different fault.
    return f"{code}: {_VARIABLE.sub('?', fault.reason)[:_MAX_REASON_LENGTH]}"
