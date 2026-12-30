from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Generator, Iterable, Mapping
from contextlib import contextmanager
from functools import lru_cache
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, quote, unquote_plus, urlencode, urlsplit, urlunsplit

from schemathesis.config import SanitizationConfig
from schemathesis.core import SCHEMATHESIS_TEST_CASE_HEADER, media_types
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.mutations import OperatorKind
from schemathesis.core.output.sanitization import (
    is_sensitive_name,
    sanitize_cookies,
    sanitize_headers,
    sanitize_pairs,
    sanitize_query,
    sanitize_url,
    sanitized_copy,
)
from schemathesis.core.parameters import (
    RAW_QUERY_STRING_KEY,
    DelimitedValue,
    ParameterLocation,
    RawQueryString,
    split_delimited_query,
)
from schemathesis.core.transforms import TEMPLATE_PLACEHOLDER, query_value_as_sent, to_wire_string, to_wire_text
from schemathesis.core.transport import USER_AGENT, find_header, has_header, split_cookie_header
from schemathesis.generation.meta import CoveragePhaseData, CoverageScenario, FuzzingPhaseData, StatefulPhaseData
from schemathesis.transport import SerializationContext, Serializer
from schemathesis.transport.serialization import COOKIE_SAFE_CHARACTERS, encode_cookie_text

if TYPE_CHECKING:
    import requests
    from requests import PreparedRequest
    from requests.structures import CaseInsensitiveDict

    from schemathesis.generation.case import Case


#: Transport keyword arguments that replace the generated request body.
BODY_KWARGS = ("json", "data", "content", "files")


QueryParameters = Mapping[str, Any] | Iterable[tuple[str, Any]] | str | bytes


def normalize_params(params: QueryParameters | None) -> Mapping[str, Any] | str | None:
    """Query parameters in any form `requests` accepts, as a mapping or a query string."""
    if isinstance(params, bytes):
        return params.decode()
    if params is None or isinstance(params, (str, Mapping)):
        return params
    normalized: dict[str, list[Any]] = {}
    for name, value in params:
        normalized.setdefault(name, []).extend(value if isinstance(value, (list, tuple)) else [value])
    return normalized


def params_by_name(params: QueryParameters | None) -> Mapping[str, Any]:
    """Query parameters by their decoded names."""
    params = normalize_params(params)
    if isinstance(params, str):
        return parse_qs(params.lstrip("?"), keep_blank_values=True)
    return params or {}


def replaces_body(kwargs: Mapping[str, Any]) -> bool:
    """Whether the caller passes its own request body, so the generated one is not sent."""
    return any(key in kwargs for key in BODY_KWARGS)


def is_form_data(data: object) -> bool:
    """Whether `data` holds form fields rather than an already encoded body."""
    return bool(data) and isinstance(data, (Mapping, list, tuple))


def is_sent_as(media_type: str, kwargs: Mapping[str, Any]) -> bool:
    """Whether the body has the declared `media_type`, unlike a form or JSON the caller passes in its place."""
    if kwargs.get("files") or is_form_data(kwargs.get("data")):
        return False
    if kwargs.get("json") is None:
        return True
    # A JSON document is also valid YAML and a valid line of JSON Lines.
    return (
        media_types.is_json(media_type) or media_types.is_yaml(media_type) or media_types.is_json_sequence(media_type)
    )


def serialize_body(case: Case, serializer: Serializer | None, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Transport arguments for the generated body.

    A body the caller passes replaces it, so it is not serialized: transports pick one of `data` and `json` when given
    both, which can drop the caller's body.
    """
    if serializer is None or replaces_body(kwargs):
        return {}
    return serializer(SerializationContext(case=case), case.operation.schema.prepare_request_body(case))


def drops_auth(kwargs: Mapping[str, Any]) -> bool:
    """Whether the caller asks to send the request without credentials."""
    return "auth" in kwargs and kwargs["auth"] is None


def body_with_credentials(case: Case, kwargs: Mapping[str, Any]) -> dict[str, bytes]:
    """Transport argument with the generated body and the credentials it carries, which are valid for one send.

    Empty if the body has no credentials. An explicit `auth=None` drops them.
    """
    if replaces_body(kwargs) or drops_auth(kwargs):
        return {}
    body = case.operation.schema.body_with_credentials(case)
    return {"data": body} if body is not None else {}


@lru_cache
def get_default_headers() -> CaseInsensitiveDict:
    from requests.utils import default_headers

    headers = default_headers()
    headers["User-Agent"] = USER_AGENT
    return headers


def prepare_headers(case: Case, headers: Mapping[str, object] | None = None) -> CaseInsensitiveDict:
    prepared_headers = get_default_headers().copy()
    if case.headers:
        prepared_headers.update(serialize_containers(case, dict(case.headers), ParameterLocation.HEADER))
    prepared_headers.setdefault(SCHEMATHESIS_TEST_CASE_HEADER, case.id)
    if headers:
        prepared_headers.update(headers)
    for name, value in list(prepared_headers.items()):
        if type(value) is not str and _is_boolean_or_number(value):
            prepared_headers[name] = to_wire_string(value)
    return prepared_headers


def scalars_as_json_text(values: dict[str, Any]) -> dict[str, Any]:
    """Booleans and numbers written as their JSON text, e.g. `True` -> "true"."""
    if all(type(value) is str or not _is_boolean_or_number(value) for value in values.values()):
        return values
    return {name: to_wire_string(value) if _is_boolean_or_number(value) else value for name, value in values.items()}


def _is_boolean_or_number(value: object) -> bool:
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


def _normalize_query_component(params: Mapping[str, Any] | str | None) -> str:
    if isinstance(params, str):
        return params.lstrip("?")
    return urlencode(params or {}, doseq=True)


def _merge_query_components(left: Any, right: Any) -> str:
    left_chunk = _normalize_query_component(left)
    right_chunk = _normalize_query_component(right)
    if not left_chunk:
        return right_chunk
    if not right_chunk:
        return left_chunk
    return f"{left_chunk}&{right_chunk}"


def prepare_query(case: Case) -> dict[str, Any] | str | None:
    """Build the query for the wire: raw and delimited parts become a pre-encoded string."""
    params: dict[str, Any] | str | None = case.query
    raw_query = None
    if isinstance(params, Mapping):
        params = scalars_as_json_text(serialize_containers(case, dict(params), ParameterLocation.QUERY))
        params = {key: query_value_as_sent(value) for key, value in params.items()}
        marker_value = params.get(RAW_QUERY_STRING_KEY)
        if isinstance(marker_value, RawQueryString):
            raw_query = str(params.pop(RAW_QUERY_STRING_KEY))
        delimited_raw, params = split_delimited_query(params)
        if delimited_raw:
            raw_query = delimited_raw if raw_query is None else _merge_query_components(raw_query, delimited_raw)
    if raw_query is not None:
        return _merge_query_components(raw_query, params)
    return params


def merge_params(params: Mapping[str, Any] | str | None, added: Mapping[str, Any] | str) -> dict[str, Any] | str:
    """Query `params` with the `added` ones, which replace those with the same name unless either is a query string."""
    if isinstance(params, str) or isinstance(added, str):
        return _merge_query_components(params, added)
    return {**(params or {}), **added}


def without_query_parameters(query: QueryParameters, names: Collection[str]) -> dict[str, Any] | str:
    """Copy of `query` without the named parameters, leaving the rest of a query string as written."""
    if isinstance(query, Mapping):
        return {name: value for name, value in query.items() if name not in names}
    text = _normalize_query_component(normalize_params(query))
    return "&".join(part for part in text.split("&") if unquote_plus(part.partition("=")[0]) not in names)


@contextmanager
def query_by_name(case: Case) -> Generator[None, None, None]:
    """Make `case.query` a dictionary inside the block, even if a hook replaced it with a query string or pairs.

    Only parameters changed in the block are written back.
    """
    query: object = case.query
    if not isinstance(query, (str, bytes, list, tuple)):
        yield
        return
    text = _normalize_query_component(normalize_params(query))
    before = {name: values[0] if len(values) == 1 else values for name, values in params_by_name(text).items()}
    # Set directly, so that reading parameters does not count as an edit.
    object.__setattr__(case, "query", dict(before))
    try:
        yield
        after = case.query
    finally:
        object.__setattr__(case, "query", query)
    added = {name: value for name, value in after.items() if name not in before or value != before[name]}
    replaced = added.keys() | (before.keys() - after.keys())
    if replaced:
        case.query = cast("dict[str, Any]", merge_params(without_query_parameters(text, replaced), added))


def prepend_query(url_query: str, params: Any) -> str:
    """Query string that network transports send for a URL with `url_query` and separate `params`."""
    import requests

    prepared = requests.PreparedRequest()
    prepared.prepare_url(f"http://localhost/?{url_query}", params)
    return urlsplit(prepared.url or "").query


def serialize_cookies(case: Case) -> dict[str, Any] | None:
    """Cookies of `case`, with object and array values in the wire form the schema declares for them."""
    cookies = case.cookies
    if not cookies:
        return cookies
    cookies = scalars_as_json_text(serialize_containers(case, cookies, ParameterLocation.COOKIE))
    return {name: _encode_cookie_value(value) for name, value in cookies.items()}


def get_header_cookies(case: Case, headers: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Cookies from the `Cookie` header of `case` and the one in `headers`, which wins.

    `None` if there is no such header, or it is not a list of cookies and has to be sent as written.
    """
    from requests.structures import CaseInsensitiveDict

    own = split_cookie_header(find_header((case.headers or {}).items(), "Cookie"))
    if headers and has_header(headers, "Cookie"):
        # Of the same header in different letter case, the last one is sent, as for other headers.
        passed = split_cookie_header(CaseInsensitiveDict(headers)["Cookie"])
        cookies = {**(own or {}), **passed} if passed is not None else None
    else:
        cookies = own
    if cookies is None:
        return None
    if has_header(get_removed_headers(case), "Cookie"):
        return {}
    # A negative case keeps the cookies it makes invalid or leaves out
    negated = {
        *get_removed_cookies(case),
        *(_get_mutated_names(case, ParameterLocation.COOKIE) & {*(case.cookies or {})}),
    }
    return {name: value for name, value in cookies.items() if name not in negated}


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


def get_removed_headers(case: Case) -> list[str]:
    if case.meta is None:
        return []

    phase_data = case.meta.phase.data

    # A `before_call` hook that restores the header flips the mode to positive, which stops the exclusion.
    if not case.meta.generation.mode.is_negative:
        return []

    if case.meta.left_out_header is not None:
        left_out = case._left_out_header
        return [left_out] if left_out is not None else []

    if isinstance(phase_data, (FuzzingPhaseData, StatefulPhaseData)):
        # Exclude only removed parameters; a constraint-violating value must reach the server.
        case_headers: Mapping[str, Any] = case.headers or {}
        excluded: list[str] = []
        for mutation in phase_data.mutations:
            # A nested mutation's `parameter` is an inner property that may share a real header's name.
            if mutation.parameter_location != ParameterLocation.HEADER or mutation.path:
                continue
            if mutation.operator == OperatorKind.REMOVE_REQUIRED_PROPERTY:
                if mutation.parameter is not None:
                    excluded.append(mutation.parameter)
            elif mutation.operator == OperatorKind.NEGATE_CONSTRAINTS and "required" in mutation.keywords:
                if mutation.parameter is not None:
                    excluded.append(mutation.parameter)
                elif isinstance(mutation.original_value, list):
                    # Exclude exactly the omitted required names, so default or session auth does not re-add them.
                    excluded.extend(name for name in mutation.original_value if isinstance(name, str))
        # A hook may have set a removed header again while another location keeps the case negative.
        return [name for name in excluded if name not in case_headers]

    return []


def get_session_headers(case: Case, session: requests.Session) -> Mapping[str, Any]:
    """Headers of `session` to send with `case`.

    A header the case has itself replaces a library default, and any value when a negative case makes it invalid.
    """
    from requests.utils import default_headers

    invalid = {name.lower() for name in _get_mutated_names(case, ParameterLocation.HEADER)}
    # Headers the case leaves out have no value of their own to send.
    own = {name.lower() for name in case.headers or {}}
    defaults = default_headers().items()
    return {
        name: value
        for name, value in case._without_hook_headers(session.headers).items()
        if name.lower() not in own or (name.lower() not in invalid and (name, value) not in defaults)
    }


def is_authorization_negated(case: Case) -> bool:
    """Whether a negative case leaves out `Authorization` or makes it invalid, so no other login may replace it."""
    negated = [*get_removed_headers(case), *_get_mutated_names(case, ParameterLocation.HEADER)]
    return has_header(negated, "Authorization")


def _get_mutated_names(case: Case, location: ParameterLocation) -> set[str]:
    """Names of the parameters at `location` that a negative case makes invalid."""
    meta = case.meta
    data = meta.phase.data if meta is not None and meta.generation.mode.is_negative else None
    if isinstance(data, CoveragePhaseData):
        if data.parameter_location == location and data.parameter is not None:
            return {data.parameter}
    elif isinstance(data, (FuzzingPhaseData, StatefulPhaseData)):
        # `parameter` may name a property inside the parameter; the path starts with the parameter itself.
        return {
            str(mutation.path[0])
            for mutation in data.mutations
            if mutation.parameter_location == location and mutation.path
        }
    return set()


def get_session_params(case: Case, params: Mapping[str, Any]) -> dict[str, Any]:
    """Query `params` of a session to send with `case`: all but the ones a negative case leaves out."""
    if not params:
        return {}
    left_out = _get_left_out_names(case, ParameterLocation.QUERY)
    return {name: value for name, value in params.items() if name not in left_out}


def get_removed_cookies(case: Case) -> list[str]:
    """Names of required cookies that a negative case leaves out."""
    return _get_left_out_names(case, ParameterLocation.COOKIE)


def _get_left_out_names(case: Case, location: ParameterLocation) -> list[str]:
    """Names of required parameters at `location` that a negative case leaves out."""
    data = case.meta.phase.data if case.meta is not None else None
    required: list[Any] = []
    if isinstance(data, CoveragePhaseData):
        if data.scenario == CoverageScenario.MISSING_PARAMETER and data.parameter_location == location:
            required.append(data.parameter)
    elif isinstance(data, (FuzzingPhaseData, StatefulPhaseData)):
        # `data` names no location when several are mutated, but each mutation names its own.
        for mutation in data.mutations:
            is_at_location = mutation.parameter_location == location and not mutation.path
            # The list holds all required parameters, including those the case still has.
            if is_at_location and isinstance(mutation.original_value, list):
                required.extend(mutation.original_value)
    container = case.get_container(location)
    own = container if isinstance(container, Mapping) else {}
    return [name for name in required if name not in own]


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
            kwargs["cookies"] = sanitize_cookies(dict(kwargs["cookies"]), config=config)
        if kwargs["params"]:
            kwargs["params"] = sanitize_query(kwargs["params"], config=config)
        # A JSON body can be rooted at a dict or a list; both may contain sensitive values.
        if isinstance(kwargs.get("json"), (dict, list)):
            kwargs["json"] = sanitized_copy(kwargs["json"], config=config)
        if isinstance(kwargs.get("data"), Mapping):
            kwargs["data"] = sanitized_copy(dict(kwargs["data"]), config=config)
        elif isinstance(kwargs.get("data"), (list, tuple)):
            kwargs["data"] = sanitize_pairs(kwargs["data"], config=config)
        if kwargs.get("files"):
            kwargs["files"] = _sanitize_multipart_files(kwargs["files"], config=config)

    request = requests.Request(**kwargs).prepare()
    # Auth objects run inside `prepare()` and may add credentials to headers or the URL.
    if config.enabled and kwargs.get("auth") is not None:
        assert request.url is not None
        request.url = sanitize_url(request.url, config=config)
        sanitize_headers(request.headers, config=config)
    _normalize_multipart_boundary(request)
    if has_header(get_removed_headers(case), "Content-Type"):
        # `prepare()` sets it from the body.
        request.headers.pop("Content-Type", None)
    return request


def _sanitize_multipart_files(
    files: list[tuple[str, tuple[Any, ...]]], *, config: SanitizationConfig
) -> list[tuple[str, tuple[Any, ...]]]:
    """Multipart parts with the content of sensitive fields replaced; filenames and content types are kept."""
    return [
        (name, (part[0], config.replacement, *part[2:])) if is_sensitive_name(name, config=config) else (name, part)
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
