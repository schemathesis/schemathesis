from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit

from schemathesis.config import SanitizationConfig
from schemathesis.core import SCHEMATHESIS_TEST_CASE_HEADER, media_types
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.mutations import OperatorKind
from schemathesis.core.output.sanitization import is_sensitive_key, sanitize_headers, sanitize_url, sanitize_value
from schemathesis.core.parameters import DelimitedValue, ParameterLocation
from schemathesis.core.transforms import TEMPLATE_PLACEHOLDER, deepclone, to_wire_string, to_wire_text
from schemathesis.core.transport import USER_AGENT
from schemathesis.generation.meta import CoveragePhaseData, CoverageScenario, FuzzingPhaseData, StatefulPhaseData
from schemathesis.transport.serialization import COOKIE_SAFE_CHARACTERS, encode_cookie_text

if TYPE_CHECKING:
    from requests import PreparedRequest
    from requests.structures import CaseInsensitiveDict

    from schemathesis.generation.case import Case


#: Transport keyword arguments that replace the generated request body.
BODY_KWARGS = ("json", "data", "content", "files")


def replaces_body(kwargs: Mapping[str, Any]) -> bool:
    """Whether the caller passes its own request body, so the generated one is not sent."""
    return any(key in kwargs for key in BODY_KWARGS)


@lru_cache
def get_default_headers() -> CaseInsensitiveDict:
    from requests.utils import default_headers

    headers = default_headers()
    headers["User-Agent"] = USER_AGENT
    return headers


def prepare_headers(case: Case, headers: dict[str, str] | None = None) -> CaseInsensitiveDict:
    default_headers = get_default_headers().copy()
    if case.headers:
        default_headers.update(serialize_containers(case, dict(case.headers), ParameterLocation.HEADER))
    default_headers.setdefault(SCHEMATHESIS_TEST_CASE_HEADER, case.id)
    if headers:
        default_headers.update(headers)
    for name, value in list(default_headers.items()):
        if type(value) is not str and _is_scalar(value):
            default_headers[name] = to_wire_string(value)
    return default_headers


def scalars_as_json_text(values: dict[str, Any]) -> dict[str, Any]:
    """Booleans and numbers written as their JSON text, e.g. `True` -> "true"."""
    if all(type(value) is str or not _is_scalar(value) for value in values.values()):
        return values
    return {name: to_wire_string(value) if _is_scalar(value) else value for name, value in values.items()}


def _is_scalar(value: object) -> bool:
    # `None` is left alone: clients drop such parameters and headers.
    return isinstance(value, (bool, int, float))


def prepare_cookies(cookies: dict[str, Any]) -> dict[str, Any]:
    """Percent-encode cookie values that cannot go on the wire as Latin-1 header bytes."""
    if not any(isinstance(value, str) and not _is_latin1(value) for value in cookies.values()):
        return cookies
    return {
        name: quote(value, safe=COOKIE_SAFE_CHARACTERS) if isinstance(value, str) and not _is_latin1(value) else value
        for name, value in cookies.items()
    }


def _is_latin1(value: str) -> bool:
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def serialize_containers(case: Case, values: dict[str, Any], location: ParameterLocation) -> dict[str, Any]:
    """`values` with object and array values in the wire form the schema declares for them at `location`."""
    containers = {name: value for name, value in values.items() if isinstance(value, (dict, list))}
    if not containers:
        return values
    serializer = case.operation.get_parameter_serializer(location)
    if serializer is None:
        return values
    return {
        **{name: value for name, value in values.items() if name not in containers},
        **serializer(containers),
    }


def serialize_cookies(case: Case) -> dict[str, Any] | None:
    """Cookies of `case`, with object and array values in the wire form the schema declares for them."""
    cookies = case.cookies
    if not cookies:
        return cookies
    cookies = scalars_as_json_text(serialize_containers(case, cookies, ParameterLocation.COOKIE))
    return {name: _encode_cookie_value(value) for name, value in cookies.items()}


def _encode_cookie_value(value: object) -> object:
    # Containers the schema has no style for, such as undeclared cookies, go as percent-encoded JSON text
    if isinstance(value, (dict, list)):
        return quote(to_wire_text(value), safe=COOKIE_SAFE_CHARACTERS)
    # Serialized containers hold their items encoded and the delimiters of their style literal
    if isinstance(value, DelimitedValue):
        return value.encoded
    if isinstance(value, str):
        return encode_cookie_text(value)
    return value


def get_exclude_headers(case: Case) -> list[str]:
    if case.meta is None:
        return []

    phase_data = case.meta.phase.data

    # A `before_call` hook that restores the header flips the mode to positive, which stops the exclusion.
    if not case.meta.generation.mode.is_negative or phase_data.parameter_location != ParameterLocation.HEADER:
        return []

    if isinstance(phase_data, CoveragePhaseData) and phase_data.scenario == CoverageScenario.MISSING_PARAMETER:
        return [phase_data.parameter] if phase_data.parameter is not None else []

    if isinstance(phase_data, (FuzzingPhaseData, StatefulPhaseData)):
        # Exclude only removed parameters; a constraint-violating value must reach the server.
        case_headers: Mapping[str, Any] = case.headers or {}
        excluded: list[str] = []
        for mutation in phase_data.mutations:
            # A nested mutation's `parameter` is an inner property that may share a real header's name.
            if mutation.path:
                continue
            if mutation.operator == OperatorKind.REMOVE_REQUIRED_PROPERTY:
                if mutation.parameter is not None:
                    excluded.append(mutation.parameter)
            elif mutation.operator == OperatorKind.NEGATE_CONSTRAINTS and "required" in mutation.keywords:
                if mutation.parameter is not None:
                    excluded.append(mutation.parameter)
                elif isinstance(mutation.original_value, list):
                    # Exclude exactly the omitted required names, so default or session auth does not re-add them.
                    excluded.extend(
                        name for name in mutation.original_value if isinstance(name, str) and name not in case_headers
                    )
        return excluded

    return []


def prepare_url(case: Case, base_url: str | None) -> str:
    base_url = base_url or case.operation.base_url
    assert base_url is not None
    return case.operation.schema.build_request_url(case, base_url)


def base_url_from_request_url(case: Case, url: str) -> str:
    """Base URL that `case` was sent to as `url`, i.e. `url` without the operation path and query."""
    parts = urlsplit(url)
    path_segments = prepare_path(case.path, case.path_parameters).lstrip("/").split("/")
    base_path = "/".join(parts.path.split("/")[: -len(path_segments)])
    return urlunsplit((parts.scheme, parts.netloc, base_path, "", ""))


@lru_cache(maxsize=128)
def normalize_base_url(base_url: str | None, host: str = "localhost") -> str | None:
    """`base_url` with `host` filled in when it has no hostname, as for in-process apps."""
    if base_url is None:
        return None
    parts = urlsplit(base_url)
    if not parts.hostname:
        path = parts.path or ""
        return urlunsplit(("http", host, path or "", "", ""))
    return base_url


def _client_host(app: object) -> str:
    """`Host` that requests to `app` send."""
    from schemathesis.python import asgi, wsgi
    from schemathesis.transport import is_asgi_app

    return asgi.HOST if is_asgi_app(app) else wsgi.HOST


@lru_cache
def _split_path_template(path: str) -> tuple[tuple[str, ...], bool]:
    # Literal text and placeholder names alternate; a brace left in the literal text makes the template malformed.
    parts = tuple(TEMPLATE_PLACEHOLDER.split(path))
    return parts, any("{" in literal or "}" in literal for literal in parts[::2])


def prepare_path(path: str, parameters: dict[str, Any] | None) -> str:
    if "{" not in path and "}" not in path:
        return path
    params = parameters or {}
    parts, is_malformed = _split_path_template(path)
    pieces = list(parts)
    for index in range(1, len(pieces), 2):
        name = pieces[index]
        if name not in params:
            raise InvalidSchema(f"Path parameter '{name}' is not defined")
        value = params[name]
        if type(value) is str:
            pieces[index] = value
        elif isinstance(value, (list, dict)):
            # Negative cases put containers where a scalar belongs; their text may hold `?`, `#` or `/`.
            pieces[index] = quote(to_wire_string(value), safe="")
        else:
            pieces[index] = to_wire_string(value)
    if is_malformed:
        raise InvalidSchema(f"Malformed path template: `{path}`")
    return "".join(pieces)


def prepare_request(
    case: Case, headers: Mapping[str, Any] | None, *, config: SanitizationConfig, base_url: str | None = None
) -> PreparedRequest:
    import requests

    from schemathesis.transport.requests import REQUESTS_TRANSPORT

    # The host the case was (or would be) sent to, so a rendered command reproduces the request that ran.
    base_url = normalize_base_url(
        base_url or case._base_url or case.operation.base_url, host=_client_host(case.operation.app)
    )
    kwargs = REQUESTS_TRANSPORT.serialize_case(case, base_url=base_url, headers=headers)
    if config.enabled:
        kwargs["url"] = sanitize_url(kwargs["url"], config=config)
        kwargs["headers"] = dict(kwargs["headers"])
        sanitize_headers(kwargs["headers"], config=config)
        if kwargs["cookies"]:
            kwargs["cookies"] = dict(kwargs["cookies"])
            sanitize_value(kwargs["cookies"], config=config)
        if kwargs["params"]:
            if isinstance(kwargs["params"], Mapping):
                kwargs["params"] = dict(kwargs["params"])
                sanitize_value(kwargs["params"], config=config)
            elif isinstance(kwargs["params"], str):
                kwargs["params"] = _sanitize_query_string(kwargs["params"], config=config)
            elif isinstance(kwargs["params"], (list, tuple)):
                kwargs["params"] = _sanitize_pairs(kwargs["params"], config=config)
        # A JSON body can be rooted at a dict or a list; both may contain sensitive values.
        if isinstance(kwargs.get("json"), (dict, list)):
            kwargs["json"] = deepclone(kwargs["json"])
            sanitize_value(kwargs["json"], config=config)
        if isinstance(kwargs.get("data"), Mapping):
            kwargs["data"] = deepclone(dict(kwargs["data"]))
            sanitize_value(kwargs["data"], config=config)
        elif isinstance(kwargs.get("data"), (list, tuple)):
            kwargs["data"] = _sanitize_pairs(kwargs["data"], config=config)
        if kwargs.get("files"):
            kwargs["files"] = _sanitize_multipart_files(kwargs["files"], config=config)

    request = requests.Request(**kwargs).prepare()
    # Auth objects run inside `prepare()` and may add credentials to headers or the URL.
    if config.enabled and kwargs.get("auth") is not None:
        assert request.url is not None
        request.url = sanitize_url(request.url, config=config)
        sanitize_headers(request.headers, config=config)
    _normalize_multipart_boundary(request)
    return request


def _sanitize_pairs(
    pairs: Sequence[tuple[object, object]], *, config: SanitizationConfig
) -> list[tuple[object, object]]:
    """Name-value pairs with the values of sensitive names replaced; order and repeated names are kept."""
    return [
        (name, config.replacement)
        if is_sensitive_key(name, keys_to_sanitize=config.keys_to_sanitize, sensitive_markers=config.sensitive_markers)
        else (name, value)
        for name, value in pairs
    ]


def _sanitize_multipart_files(
    files: list[tuple[str, tuple[Any, ...]]], *, config: SanitizationConfig
) -> list[tuple[str, tuple[Any, ...]]]:
    """Multipart parts with the content of sensitive fields replaced; filenames and content types are kept."""
    return [
        (name, (part[0], config.replacement, *part[2:]))
        if is_sensitive_key(name, keys_to_sanitize=config.keys_to_sanitize, sensitive_markers=config.sensitive_markers)
        else (name, part)
        for name, part in files
    ]


# Matches the `boundary` parameter of a `Content-Type` value, quoted or bare.
_BOUNDARY_PARAMETER = re.compile(r'boundary=("[^"]*"|[^;\s]*)', re.IGNORECASE)


def _normalize_multipart_boundary(request: PreparedRequest) -> None:
    """Re-key a multipart payload to a boundary derived from its content.

    The declared and in-body boundaries stay in step, so the rendered command runs and is stable across renders.
    """
    content_type = request.headers.get("Content-Type")
    body = request.body
    if not isinstance(content_type, str) or not media_types.is_multipart(content_type):
        return
    if not isinstance(body, bytes):
        return
    delimiter, separator, _ = body.partition(b"\r\n")
    if not separator or not delimiter.startswith(b"--"):
        return
    # A body with no parts starts with the closing delimiter, whose trailing `--` is not part of the boundary.
    existing = delimiter[2:].removesuffix(b"--")
    if not existing:
        return
    # 32 hex characters, the boundary shape multipart encoders produce
    boundary = hashlib.sha256(body.replace(existing, b"")).hexdigest()[:32]
    request.body = body.replace(existing, boundary.encode())
    if _BOUNDARY_PARAMETER.search(content_type):
        request.headers["Content-Type"] = _BOUNDARY_PARAMETER.sub(f"boundary={boundary}", content_type, count=1)
    else:
        request.headers["Content-Type"] = f"{content_type}; boundary={boundary}"
    request.prepare_content_length(request.body)


def _sanitize_query_string(query: str, *, config: SanitizationConfig) -> str:
    parts = []
    for chunk in query.split("&"):
        if not chunk:
            continue
        if "=" not in chunk:
            # Bare key with no value (e.g. raw query string flags); preserve as-is
            parts.append(chunk)
        else:
            key, _, value = chunk.partition("=")
            lower_key = key.lower()
            if lower_key in config.keys_to_sanitize or any(marker in lower_key for marker in config.sensitive_markers):
                parts.append(f"{key}={quote_plus(config.replacement)}")
            else:
                parts.append(chunk)
    return "&".join(parts)
