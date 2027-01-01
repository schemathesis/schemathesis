"""Payload formatting for WFC login requests."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from schemathesis.core import media_types
from schemathesis.core.transport import find_header

if TYPE_CHECKING:
    from .auth import LoginEndpoint


def format_login_payload(config: LoginEndpoint) -> tuple[str | None, str | None]:
    """The login request body and its content type, if the config tells it."""
    content_type = config.content_type or find_header(
        ((header.name, header.value) for header in config.headers), "Content-Type"
    )
    credentials = config.credentials
    if credentials is None:
        return config.payload_raw, content_type
    content_type = content_type or "application/json"
    fields = {credentials.username_field: credentials.username, credentials.password_field: credentials.password}
    if media_types.is_json(content_type):
        return json.dumps(fields), content_type
    if media_types.is_form_urlencoded(content_type):
        return urlencode(fields), content_type
    raise ValueError(
        f"Unsupported content type for username/password payload: '{content_type}'. "
        f"Supported types: 'application/json', 'application/x-www-form-urlencoded'"
    )
