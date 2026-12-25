from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from schemathesis.core.errors import InvalidSchema

# Server variable names are literal, so `{v.x}` refers to one variable rather than an attribute lookup.
SERVER_VARIABLE = re.compile(r"\{([^{}]*)\}")


def format_server_url(
    server: object, *, scope_label: str = "servers[0]", variables: Mapping[str, str] | None = None
) -> str:
    """Validate a Server Object and return its ``url`` with variables substituted.

    ``scope_label`` prefixes error messages (``operation.servers[0]``); ``variables`` override spec defaults.
    """
    if not isinstance(server, dict):
        raise InvalidSchema(f"'{scope_label}' must be a server object")
    url = server.get("url")
    if not isinstance(url, str):
        raise InvalidSchema(f"'{scope_label}.url' must be a string")
    spec_variables = server.get("variables", {})
    if not isinstance(spec_variables, dict):
        raise InvalidSchema(f"'{scope_label}.variables' must be a mapping")
    defaults: dict[str, Any] = {}
    for name, spec in spec_variables.items():
        if variables and name in variables:
            defaults[name] = variables[name]
        elif not isinstance(spec, dict) or "default" not in spec:
            raise InvalidSchema(f"'{scope_label}.variables.{name}' must be an object with a 'default' field")
        else:
            defaults[name] = spec["default"]
    if variables:
        for name, value in variables.items():
            if name not in defaults:
                defaults[name] = value
    remainder = SERVER_VARIABLE.sub("", url)
    if "{" in remainder or "}" in remainder:
        raise InvalidSchema(f"'{scope_label}.url' is not a valid URL template: unbalanced braces")

    def substitute(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in defaults:
            raise InvalidSchema(f"'{scope_label}.url' references undefined variable: {name!r}")
        return str(defaults[name])

    formatted = SERVER_VARIABLE.sub(substitute, url)
    try:
        urlsplit(formatted)
    except ValueError as exc:
        raise InvalidSchema(f"'{scope_label}.url' is not a valid URL: {exc}") from exc
    return formatted


def resolve_operation_base_url(
    *,
    operation: Mapping[str, Any],
    path_item: Mapping[str, Any] | None,
    fallback_base_url: str,
    location: str | None,
    variables: Mapping[str, str] | None = None,
) -> str:
    """Base URL from the operation's servers, else the path item's, else ``fallback_base_url``.

    ``variables`` override spec defaults; a relative server URL takes the scheme and host of ``location``.
    """
    server, scope_label = _select_server(operation, path_item)
    if server is None:
        return fallback_base_url
    formatted = format_server_url(server, scope_label=scope_label, variables=variables)
    parts = urlsplit(formatted)
    if parts.netloc:
        return formatted
    location_parts = urlsplit(location or "")
    return urlunsplit((location_parts.scheme, location_parts.netloc, parts.path or "/", "", ""))


def is_another_host(url: str, location: str | None) -> bool:
    """Whether `url` is on another host than the HTTP `location` of the schema; ports are not compared."""
    if urlsplit(location or "").scheme not in ("http", "https"):
        return False
    assert location is not None
    try:
        return _hosts_in(url) != _hosts_in(location)
    except ValueError:
        return True


def _hosts_in(url: str) -> tuple[str | None, str | None]:
    # Parsers disagree on malformed URLs like `http://a\@b/`, and `requests` connects to the host `urllib3` finds.
    from urllib3.util import parse_url

    return urlsplit(url).hostname, parse_url(url).host


def _select_server(
    operation: Mapping[str, Any], path_item: Mapping[str, Any] | None
) -> tuple[object, str] | tuple[None, str]:
    for source, label in ((operation, "operation.servers"), (path_item, "path.servers")):
        if source is None:
            continue
        servers = source.get("servers")
        if servers is None:
            continue
        if not isinstance(servers, list):
            raise InvalidSchema(f"'{label}' must be a list of server objects")
        if servers:
            return servers[0], f"{label}[0]"
    return None, ""
