"""WS-Security login in the header of SOAP messages."""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from schemathesis.transport.serialization import escape_xml

if TYPE_CHECKING:
    from schemathesis.config import WSSecurityAuthConfig

_OASIS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
WSSE_NAMESPACE = f"{_OASIS}wssecurity-secext-1.0.xsd"
WSU_NAMESPACE = f"{_OASIS}wssecurity-utility-1.0.xsd"
SECURITY_HEADER = f"{{{WSSE_NAMESPACE}}}Security"
_PASSWORD_TYPES = {
    "text": f"{_OASIS}username-token-profile-1.0#PasswordText",
    "digest": f"{_OASIS}username-token-profile-1.0#PasswordDigest",
}
_BASE64_BINARY = f"{_OASIS}soap-message-security-1.0#Base64Binary"


def write_login(config: WSSecurityAuthConfig) -> str:
    """`Security` header for one message: services refuse a nonce they have seen and a time that is long ago."""
    # Hypothesis seeds `random`, so its values repeat.
    nonce = secrets.token_bytes(16)
    created = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    password = config.password
    if config.password_type == "digest":
        password = _encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest())
    return (
        f'<wsse:Security xmlns:wsse="{WSSE_NAMESPACE}" xmlns:wsu="{WSU_NAMESPACE}" soap:mustUnderstand="1">'
        f"<wsse:UsernameToken><wsse:Username>{escape_xml(config.username)}</wsse:Username>"
        f'<wsse:Password Type="{_PASSWORD_TYPES[config.password_type]}">{escape_xml(password)}</wsse:Password>'
        f'<wsse:Nonce EncodingType="{_BASE64_BINARY}">{_encode(nonce)}</wsse:Nonce>'
        f"<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security>"
    )


def _encode(value: bytes) -> str:
    return base64.b64encode(value).decode()
