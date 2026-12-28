from __future__ import annotations

import binascii
import inspect
import json
import os
from collections.abc import Iterator, Mapping, MutableMapping
from functools import partial
from http.client import RemoteDisconnected
from io import BytesIO
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import getproxies

import requests
from requests.adapters import HTTPAdapter
from typing_extensions import override
from urllib3.exceptions import DecodeError, MaxRetryError, ProtocolError, ReadTimeoutError
from urllib3.filepost import encode_multipart_formdata

from schemathesis.auths import replaceable_login_cookies
from schemathesis.core import Body, NotSet, media_types
from schemathesis.core.errors import IncorrectUsage, SerializationNotPossible, is_read_timeout, read_timeout_error
from schemathesis.core.file_samples import MEDIA_TYPE_FILE_SAMPLES
from schemathesis.core.jsonschema import get_types, resolve_ref_in_bundle_of
from schemathesis.core.jsonschema.types import JsonSchemaObject, declared_types
from schemathesis.core.output.sanitization import sanitize_url
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY, ParameterLocation, RawQueryString, split_delimited_query
from schemathesis.core.rate_limit import ratelimit
from schemathesis.core.transforms import merge_at, query_value_as_sent, to_wire_text
from schemathesis.core.transport import (
    SERVER_GONE_ATTRIBUTE,
    STREAM_CUT_SHORT_ATTRIBUTE,
    Response,
    has_header,
    read_event_stream,
)
from schemathesis.generation.overrides import Override
from schemathesis.transport import BaseTransport, SerializationContext, retry_on_transport_errors
from schemathesis.transport.prepare import (
    _get_mutated_names,
    body_with_credentials,
    drops_auth,
    get_header_cookies,
    get_removed_cookies,
    get_session_params,
    is_sent_as,
    prepare_cookies,
    prepare_url,
    scalars_as_json_text,
    serialize_body,
    serialize_containers,
    serialize_cookies,
)
from schemathesis.transport.request_values import RequestValues, choose_request_values
from schemathesis.transport.serialization import (
    Binary,
    serialize_binary,
    serialize_event_stream,
    serialize_json,
    serialize_json_sequence,
    serialize_xml,
    serialize_xml_with_schema,
    serialize_yaml,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from schemathesis.config import SanitizationConfig
    from schemathesis.generation.case import Case


class SameHostRedirectsSession(requests.Session):
    """`requests.Session` that follows redirects only within the host of the redirected request."""

    @override
    def get_redirect_target(self, resp: requests.Response) -> str | None:
        target = super().get_redirect_target(resp)
        if target is None:
            return None
        # Same rule `requests` uses to decide whether credentials may follow a redirect.
        # The `requests` stubs leave this method unannotated.
        if self.should_strip_auth(resp.url, urljoin(resp.url, target)):  # type: ignore[no-untyped-call]
            return None
        return target

    @override
    def rebuild_auth(self, prepared_request: requests.PreparedRequest, response: requests.Response) -> None:
        """Keep the credentials as sent: the host is the same, and netrc would replace them."""


# Describe the client and the transfer. `requests` sets both authorization headers anew for every redirect.
_HEADERS_FOR_ANY_HOST = frozenset(
    {
        "accept",
        "accept-encoding",
        "authorization",
        "connection",
        "content-length",
        "content-type",
        "proxy-authorization",
        "transfer-encoding",
        "user-agent",
    }
)


class _SchemaSession(requests.Session):
    """`requests.Session` for a single request that keeps its credentials from other hosts it is redirected to."""

    def __init__(self) -> None:
        super().__init__()
        self._requested_url: str | None = None

    @override
    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        assert request.url is not None
        if self._requested_url is None:
            self._requested_url = request.url
        # The `requests` stubs leave this method unannotated.
        elif self.should_strip_auth(self._requested_url, request.url):  # type: ignore[no-untyped-call]
            for name in list(request.headers):
                if name.lower() not in _HEADERS_FOR_ANY_HOST:
                    del request.headers[name]
            # The session holds only cookies set by responses.
            request.prepare_cookies(self.cookies)
            kwargs["cert"] = None
        return super().send(request, **kwargs)


def request_schema(method: str, url: str, **kwargs: Any) -> requests.Response:
    """Like `requests.request`, but custom headers, cookies and the client certificate stay on the host of `url`."""
    with _SchemaSession() as session:
        return session.request(method, url, **kwargs)


_NETRC_PATHS = ("~/.netrc", "~/_netrc")


def _has_environment_settings() -> bool:
    """Whether proxies, a CA bundle or netrc credentials for `requests` are set outside of Schemathesis."""
    if getproxies() or os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE"):
        return True
    return any(os.path.exists(os.path.expanduser(path)) for path in (os.environ.get("NETRC", ""), *_NETRC_PATHS))


class ManagedCookiesSession(SameHostRedirectsSession):
    """`requests.Session` whose response cookies are dropped between generated requests."""

    def __init__(self) -> None:
        super().__init__()
        # Otherwise `requests` looks these settings up again for every request.
        self.trust_env = _has_environment_settings()


# Reserved top-level domain that no server has, so cookies that belong to it are not sent.
_NO_HOST = "invalid"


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


def _refuses_login_of_host(
    case: Case, data: dict[str, Any], kwargs: dict[str, Any], values: RequestValues, session: requests.Session | None
) -> bool:
    """Whether the login that the URL or netrc has for the host must stay out of the request."""
    if data.get("auth") is not None:
        return False
    if drops_auth(kwargs) or has_header(values.left_out_headers, "Authorization"):
        return True
    if (session is not None and session.auth) or "Authorization" not in data["headers"]:
        return False
    if case._has_explicit_auth or has_header(_get_mutated_names(case, ParameterLocation.HEADER), "Authorization"):
        return True
    configured = case.operation.schema.config.headers_for(operation=case.operation)
    return has_header(values.added_headers or {}, "Authorization") or has_header(configured, "Authorization")


def merge_params_override(data: dict[str, Any], key: str, params_override: Any) -> None:
    """Merge explicitly passed query parameters into the serialized query stored under `key`."""
    if isinstance(data.get(key), str) or isinstance(params_override, str):
        data[key] = _merge_query_components(data.get(key), params_override)
    else:
        merge_at(data, key, params_override)


class RequestsTransport(BaseTransport["requests.Session"]):
    @override
    def serialize_case(self, case: Case, **kwargs: Any) -> dict[str, Any]:
        return self.serialize_with_values(case, choose_request_values(case, headers=kwargs.get("headers")), kwargs)

    def serialize_with_values(self, case: Case, values: RequestValues, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Prepare the case for sending with the already chosen `values`."""
        base_url = kwargs.get("base_url")
        params_override = kwargs.get("params")
        cookies = kwargs.get("cookies")

        final_headers = values.headers

        media_type = case.media_type

        serializer = None
        if not isinstance(case.body, NotSet) and media_type is not None:
            media_type, serializer = self._resolve_serializer(media_type)
            # The multipart encoder picks the boundary; a header naming the bare media type leaves the body unparsable.
            if media_types.is_multipart(media_type) and final_headers.get("Content-Type") == case.media_type:
                del final_headers["Content-Type"]

        # Set content type header if needed. Multipart headers come from the encoder, which picks the boundary.
        if (
            media_type
            and not media_types.is_multipart(media_type)
            and not isinstance(case.body, NotSet)
            and is_sent_as(media_type, kwargs)
            and "content-type" not in final_headers
        ):
            final_headers["Content-Type"] = media_type

        url = prepare_url(case, base_url)

        extra = serialize_body(case, serializer, kwargs)

        if case._auth is not None:
            extra["auth"] = case._auth

        # Additional headers from serializer
        additional_headers = extra.pop("headers", None)
        if additional_headers:
            for key, value in additional_headers.items():
                final_headers.setdefault(key, value)

        params = prepare_query(case)

        case_cookies = serialize_cookies(case)
        header_cookies = get_header_cookies(case, values.added_headers)
        if header_cookies is not None:
            # Next to this header, the client sends no other cookies
            del final_headers["Cookie"]
            case_cookies = {**(case_cookies or {}), **header_cookies}

        data = {
            "method": case.method,
            "url": url,
            "cookies": case_cookies,
            "headers": final_headers,
            "params": params,
            **extra,
        }

        if params_override is not None:
            merge_params_override(data, "params", params_override)
        if cookies is not None:
            merge_at(data, "cookies", cookies)
        data["cookies"] = prepare_cookies(data["cookies"])

        for name in values.left_out_headers:
            data["headers"].pop(name, None)

        return data

    def _build_request_data(
        self, case: Case, values: RequestValues, kwargs: dict[str, Any], session: requests.Session | None
    ) -> dict[str, Any]:
        """Merge the serialized case with transport settings from config and explicit keyword arguments."""
        settings = case.operation.schema.config.request_settings_for(operation=case.operation)
        data = self.serialize_with_values(case, values, kwargs)

        if settings.verify is not None:
            data.setdefault("verify", settings.verify)
        data.setdefault("timeout", settings.network_timeout)
        if settings.cert is not None:
            data.setdefault("cert", settings.cert)

        for key, value in kwargs.items():
            if key == "base_url":
                continue
            if key not in ("headers", "cookies", "params") or key not in data:
                data[key] = value
        proxies = settings.proxies
        if proxies is not None:
            data.setdefault("proxies", proxies)
        # A request without auth gets the login from the URL or netrc, which replaces any `Authorization` header.
        if _refuses_login_of_host(case, data, kwargs, values, session):
            data["auth"] = lambda request: request
        return data

    @override
    def send(self, case: Case, *, session: requests.Session | None = None, **kwargs: Any) -> Response:
        config = case.operation.schema.config

        max_redirects = kwargs.pop("max_redirects", None)
        if max_redirects is None:
            max_redirects = config.max_redirects_for(operation=case.operation)

        values = choose_request_values(case, session=session, headers=kwargs.get("headers"))
        data = self._build_request_data(case, values, kwargs, session)
        # Unless redirects are configured, a documented redirect is the response under test, not its target.
        if max_redirects == 0 or (
            max_redirects is None and any(code.startswith("3") for code in case.operation.responses.status_codes)
        ):
            data.setdefault("allow_redirects", False)

        current_session_headers: MutableMapping[str, Any] = {}
        current_session_auth = None
        current_session_params = session.params if session is not None else {}

        if session is None:
            require_absolute_url(data, case.operation.schema.declared_base_url)
            session = SameHostRedirectsSession()
            close_session = True
        else:
            current_session_headers = session.headers
            if session.auth is not None and (
                drops_auth(kwargs) or has_header(values.left_out_headers, "Authorization")
            ):
                current_session_auth = session.auth
                session.auth = None
            close_session = False
        # `requests` raises on any redirect when `max_redirects` is 0, even with redirect following disabled.
        if max_redirects:
            session.max_redirects = max_redirects
        session.headers = {}
        if isinstance(session.params, Mapping):
            session.params = get_session_params(case, session.params)
        # The session's own cookies go out unless the case sets or leaves out the same ones, except for a generated login.
        case_cookies = data.get("cookies") or {}
        chosen_cookies = {**(get_header_cookies(case, values.added_headers) or {}), **(kwargs.get("cookies") or {})}
        for name in replaceable_login_cookies(case):
            if name in session.cookies and name not in chosen_cookies:
                case_cookies.pop(name, None)
        own_cookies = {*case_cookies, *get_removed_cookies(case)}
        session_cookies = {cookie.name: cookie.value for cookie in session.cookies if cookie.name not in own_cookies}
        hidden_cookies = [(cookie, cookie.domain) for cookie in session.cookies if cookie.name in own_cookies]
        for cookie, _ in hidden_cookies:
            # Kept in the session, so a response can still replace or delete it.
            cookie.domain = _NO_HOST

        verify = data.get("verify", True)

        try:
            rate_limit = config.rate_limit_for(operation=case.operation)
            retries = config.request_retries_for(operation=case.operation) or 0
            max_stream_events = config.max_stream_events_for(operation=case.operation)
            with ratelimit(rate_limit, config.base_url):
                response = retry_on_transport_errors(
                    partial(
                        _request_resending_on_dropped_connection,
                        session,
                        data,
                        partial(body_with_credentials, case, kwargs),
                        max_stream_events,
                        config.output.sanitization,
                        case.operation.schema.response_end_detector(case.operation),
                    ),
                    retries,
                )
            return Response.from_requests(
                response,
                verify=verify,
                _override=Override.from_send_kwargs(
                    {
                        **kwargs,
                        "headers": values.added_headers,
                        "cookies": {**session_cookies, **(kwargs.get("cookies") or {})},
                    }
                ),
                _explicit_auth=kwargs.get("auth") is not None or session.auth is not None,
            )
        except requests.exceptions.RequestException as exc:
            _mask_quoted_url(exc, config.output.sanitization)
            raise
        finally:
            session.headers = current_session_headers
            session.params = current_session_params
            if current_session_auth is not None:
                session.auth = current_session_auth
            for cookie, domain in hidden_cookies:
                cookie.domain = domain
            if close_session:
                session.close()
            elif isinstance(session, ManagedCookiesSession):
                session.cookies.clear()


def _mask_quoted_url(exc: requests.exceptions.RequestException, sanitization: SanitizationConfig) -> None:
    # urllib3 quotes the sent URL, e.g. `Max retries exceeded with url: /items?api_key=...`. Rebuilt in place, since
    # the same error is chained to the raised one, so tracebacks and pickled copies show the masked URL too.
    inner = exc.args[0] if exc.args else None
    if sanitization.enabled and isinstance(inner, MaxRetryError) and inner.url is not None:
        MaxRetryError.__init__(inner, inner.pool, sanitize_url(inner.url, config=sanitization), inner.reason)


def _request_resending_on_dropped_connection(
    session: requests.Session,
    data: dict[str, Any],
    renew_body: Callable[[], dict[str, bytes]],
    max_stream_events: int,
    sanitization: SanitizationConfig,
    is_complete: Callable[[bytearray, bool], bool] | None,
) -> requests.Response:
    # A server may close a keep-alive connection after a response without `Connection: close`, leaving a request
    # already sent on it unread. Like browsers and curl, send such a request once more on a fresh connection.
    opened = _count_opened_connections(session)
    try:
        return _request(session, {**data, **renew_body()}, max_stream_events, sanitization, is_complete)
    except requests.exceptions.ConnectionError as exc:
        if not _is_dropped_before_response(exc) or _count_opened_connections(session) != opened:
            raise
        dropped = exc
    try:
        return _request(session, {**data, **renew_body()}, max_stream_events, sanitization, is_complete)
    except requests.exceptions.RequestException as exc:
        # The fresh connection failing too means the server itself is broken; report what the original request saw.
        if isinstance(exc, requests.exceptions.ConnectionError) and not _is_dropped_before_response(exc):
            setattr(dropped, SERVER_GONE_ATTRIBUTE, True)
    raise dropped


EVENT_STREAM_CHUNK_SIZE = 64 * 1024


def _request(
    session: requests.Session,
    data: dict[str, Any],
    max_stream_events: int,
    sanitization: SanitizationConfig,
    is_complete: Callable[[bytearray, bool], bool] | None,
) -> requests.Response:
    response = session.request(**{**data, "stream": True})
    try:
        _read_response(response, data, max_stream_events, sanitization, is_complete)
    except requests.exceptions.RequestException as exc:
        # `requests` leaves the request out of errors raised while reading the body.
        exc.request = exc.request or response.request
        raise
    return response


def _read_response(
    response: requests.Response,
    data: dict[str, Any],
    max_stream_events: int,
    sanitization: SanitizationConfig,
    is_complete: Callable[[bytearray, bool], bool] | None,
) -> None:
    if media_types.is_sse(response.headers.get("Content-Type")):
        # An event stream may never end; stop reading once the request timeout passes in total.
        response._content, cut_short = read_event_stream(
            _iter_event_stream(response), data.get("timeout"), max_stream_events
        )
        # The ASGI client may have cut the stream short already
        if cut_short:
            setattr(response, STREAM_CUT_SHORT_ATTRIBUTE, True)
        response.close()
    else:
        # Read the body here, so network errors while reading it are retried like before.
        _read_body(response, data["timeout"], sanitization, is_complete)


def _read_body(
    response: requests.Response,
    timeout: float | int,
    sanitization: SanitizationConfig,
    is_complete: Callable[[bytearray, bool], bool] | None,
) -> None:
    content = bytearray()
    try:
        # Only a chunked body can stay open after a complete response; its chunks are read as they arrive.
        if is_complete is None or response.headers.get("Transfer-Encoding", "").lower() != "chunked":
            response.content  # noqa: B018
            return
        for chunk in response.iter_content(None):
            content += chunk
            if is_complete(content, False):
                response.close()
                break
    except requests.exceptions.ConnectionError as exc:
        if not is_read_timeout(exc):
            raise
        if is_complete is None or not is_complete(content, True):
            # A body that stops arriving within the timeout is reported like a response that never started.
            url = sanitize_url(response.url, config=sanitization) if sanitization.enabled else response.url
            raise read_timeout_error(url, timeout, response.request) from exc
        response.close()
    response._content = bytes(content)


def _iter_event_stream(response: requests.Response) -> Iterator[bytes]:
    # Yield bytes as they arrive; `iter_content` waits to fill a chunk or, without a chunk size, for the stream end.
    raw = response.raw
    try:
        # urllib3 before 2.2 has no `read1`; its `stream` yields each chunk of a chunked body as it arrives.
        if not hasattr(raw, "read1"):
            yield from raw.stream(EVENT_STREAM_CHUNK_SIZE, decode_content=True)
            return
        while chunk := raw.read1(EVENT_STREAM_CHUNK_SIZE, decode_content=True):
            yield chunk
    except ReadTimeoutError as exc:
        raise TimeoutError from exc
    except ProtocolError as exc:
        raise requests.exceptions.ChunkedEncodingError(exc) from exc
    except DecodeError as exc:
        raise requests.exceptions.ContentDecodingError(exc) from exc


def _count_opened_connections(session: requests.Session) -> int:
    total = 0
    for adapter in session.adapters.values():
        if not isinstance(adapter, HTTPAdapter):
            continue
        for manager in (adapter.poolmanager, *adapter.proxy_manager.values()):
            # The pool container refuses direct iteration; its key snapshot is thread-safe.
            for key in manager.pools.keys():  # noqa: SIM118
                pool = manager.pools.get(key)
                if pool is not None:
                    total += pool.num_connections
    return total


def _is_dropped_before_response(exc: requests.exceptions.ConnectionError) -> bool:
    reason = exc.args[0] if exc.args else None
    return (
        isinstance(reason, ProtocolError)
        and len(reason.args) == 2
        and isinstance(
            reason.args[1], (RemoteDisconnected, ConnectionResetError, BrokenPipeError, ConnectionAbortedError)
        )
    )


def require_absolute_url(data: dict[str, Any], declared_base_url: str | None) -> None:
    """Fail when the URL passed to `requests.Session.request` has no host.

    Some arguments can be valid for cases like ASGI integration, but at the same time they won't work for the regular
    `requests` calls. In such cases we need to avoid an obscure error message, that comes from `requests`.
    """
    url = data["url"]
    if not urlparse(url).netloc:
        stack = inspect.stack()
        method_name = "call"
        for frame in stack[1:]:
            if frame.function == "call_and_validate":
                method_name = "call_and_validate"
                break
        if declared_base_url is not None:
            suggestion = f"Your schema declares a server at {declared_base_url}:\n"
        else:
            suggestion = ""
        example = declared_base_url or "https://api.example.com"
        raise IncorrectUsage(
            "The `base_url` argument is required when specifying a schema via a file, so Schemathesis knows where to send the data.\n"
            f"{suggestion}"
            f'    schema.config.update(base_url="{example}")\n'
            f"You can also pass `base_url` to `Case.{method_name}`.\n"
            f"If you use the ASGI integration, please provide your test client "
            f"as the `session` argument to `call`.\nURL: {url}"
        )


REQUESTS_TRANSPORT = RequestsTransport()


@REQUESTS_TRANSPORT.serializer("application/json", "text/json")
def json_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    return serialize_json(value)


@REQUESTS_TRANSPORT.serializer("application/jsonl", "application/x-ndjson")
def json_lines_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    return {"data": serialize_json_sequence(value, record_start="")}


@REQUESTS_TRANSPORT.serializer("application/json-seq")
def json_text_sequence_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    # RFC 7464 starts every record with the ASCII record separator
    return {"data": serialize_json_sequence(value, record_start="\x1e")}


@REQUESTS_TRANSPORT.serializer("text/event-stream")
def event_stream_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    return {"data": serialize_event_stream(value)}


@REQUESTS_TRANSPORT.serializer(
    "text/yaml", "text/x-yaml", "text/vnd.yaml", "text/yml", "application/yaml", "application/x-yaml"
)
def yaml_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    return serialize_yaml(value)


def _should_coerce_to_bytes(item: object) -> bool:
    """Whether the item should be converted to bytes."""
    # These types are OK in forms, others should be coerced to bytes
    return isinstance(item, Binary) or not isinstance(item, ((bytes, str, int)))


def _prepare_form_data(data: dict[str, Any]) -> dict[str, Any]:
    """Make the generated data suitable for sending as multipart.

    If the schema is loose, Schemathesis can generate data that can't be sent as multipart. In these cases,
    we convert it to bytes and send it as-is, ignoring any conversion errors.

    NOTE. This behavior might change in the future.
    """
    for name, value in data.items():
        if isinstance(value, list):
            data[name] = [_prepare_form_value(item) for item in value]
        else:
            data[name] = _prepare_form_value(value)
    return data


def _prepare_form_value(item: Body) -> object:
    # Plain fields are text, so non-string values use their JSON text rather than Python's, e.g. `true`.
    if isinstance(item, (bool, dict, list)) or item is None:
        return to_wire_text(item)
    if _should_coerce_to_bytes(item):
        return serialize_binary(item)
    return item


def choose_boundary() -> str:
    """Random boundary name."""
    return binascii.hexlify(os.urandom(16)).decode("ascii")


def _encode_multipart(value: Any, boundary: str) -> bytes:
    """Encode any value as multipart.

    NOTE. It doesn't aim to be 100% correct multipart payload, but rather a way to send data which is not intended to
    be used as multipart, in cases when the API schema dictates so.
    """
    # For such cases we stringify the value and wrap it to a randomly-generated boundary
    body = BytesIO()
    body.write(f"--{boundary}\r\n".encode())
    body.write(str(value).encode())
    body.write(f"--{boundary}--\r\n".encode("latin-1"))
    return body.getvalue()


def encode_non_object_multipart(ctx: SerializationContext, value: Any) -> tuple[bytes, str]:
    """Encode a body that is not a mapping of named parts and return it with its Content-Type."""
    media_type = ctx.case.media_type or "multipart/form-data"
    main, sub = media_types.parse(media_type)
    if isinstance(value, list) and media_types.is_positional_multipart(media_type):
        # Parts of multipart types other than forms have no names, so each array item is one part, in order.
        body = ctx.case.operation.get_body_for_media_type(media_type)
        # A media type the operation does not declare gives every part the defaults for a value of any type.
        encodings, schema = ({}, {}) if body is None else (body.definition, body.resolved_schema or {})
        payload, boundary = _encode_positional_parts(ctx, value, encodings, schema, schema)
        return payload, f"{main}/{sub}; boundary={boundary}"
    # A body from an uncommon schema, e.g. `{"type": "string"}`
    boundary = choose_boundary()
    return _encode_multipart(value, boundary), f"multipart/form-data; boundary={boundary}"


def _positional_entry(container: Mapping[str, object], prefix_key: str, rest_key: str, index: int) -> dict[str, object]:
    """The entry for the array item at `index`: the one at its position, or else the one shared by the rest."""
    prefix = container.get(prefix_key)
    entry = prefix[index] if isinstance(prefix, list) and index < len(prefix) else container.get(rest_key)
    return entry if isinstance(entry, dict) else {}


def _default_part_content_type(schema: JsonSchemaObject, root_schema: JsonSchemaObject) -> str:
    # An array item is one part, so an array of primitives is JSON too, unlike a named field sent as repeated parts.
    if any(
        all(_declares_structure(resolve_ref_in_bundle_of(branch, root_schema)) for branch in group)
        for group in _alternative_groups(schema)
    ):
        return "application/json"
    if _holds_bytes(schema):
        return "application/octet-stream"
    return "text/plain"


def _holds_bytes(schema: JsonSchemaObject) -> bool:
    """Whether a part is raw bytes: a value of any type, or an encoded or binary string."""
    return "type" not in schema or _declares_binary(schema)


def _declares_binary(schema: JsonSchemaObject) -> bool:
    """Whether the schema describes bytes: a `contentEncoding` or `format: binary` string, or a Swagger 2.0 file."""
    return "contentEncoding" in schema or schema.get("format") == "binary" or schema.get("type") == "file"


def _encode_positional_parts(
    ctx: SerializationContext,
    items: list[object],
    encodings: Mapping[str, object],
    schema: JsonSchemaObject,
    root_schema: JsonSchemaObject,
) -> tuple[bytes, str]:
    """Encode array items as unnamed parts in their order, returning the payload and its boundary."""
    boundary = choose_boundary()
    payload = BytesIO()
    for index, item in enumerate(items):
        encoding = _positional_entry(encodings, "prefixEncoding", "itemEncoding", index)
        item_schema = resolve_ref_in_bundle_of(_positional_entry(schema, "prefixItems", "items", index), root_schema)
        # Without a declared content type, the item schema picks the default; with several, the first is sent.
        content_type = next(iter(media_types.parse_list(encoding.get("contentType"))), None)
        content_type = content_type or _default_part_content_type(item_schema, root_schema)
        content: Body
        if isinstance(item, list) and media_types.is_multipart(content_type):
            # A nested multipart document takes the encodings of its own parts from this item's encoding.
            content, nested_boundary = _encode_positional_parts(ctx, item, encoding, item_schema, root_schema)
            content_type = f"{content_type}; boundary={nested_boundary}"
        else:
            content, content_type = _serialize_part_value(ctx, item, item_schema, None, content_type)
        payload.write(f"--{boundary}\r\nContent-Type: {content_type}\r\n\r\n".encode())
        payload.write(serialize_binary(content))
        payload.write(b"\r\n")
    payload.write(f"--{boundary}--\r\n".encode())
    return payload.getvalue(), boundary


def _part_schema(schema: dict[str, Any]) -> dict[str, Any]:
    # An array part takes the default of its items; absent or `{}` items default to bytes like any untyped part.
    items = schema.get("items")
    if isinstance(items, dict):
        return items
    if [ty for ty in get_types(schema) if ty != "null"] == ["array"]:
        return {}
    return schema


def _declares_structure(schema: dict[str, Any]) -> bool:
    types = declared_types(schema)
    if types is not None:
        return not types.isdisjoint({"object", "array"})
    return "properties" in schema or "items" in schema or "additionalProperties" in schema


def _part_declares(schema: dict[str, Any], declares: Callable[[dict[str, Any]], bool]) -> bool:
    """Whether every schema in at least one of the part's alternative groups passes `declares`."""
    return any(all(declares(_part_schema(branch)) for branch in group) for group in _alternative_groups(schema))


def _alternative_groups(schema: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """Groups to test: the schema alone, each `allOf` member alone, the non-null `anyOf`/`oneOf` branches together."""
    groups = [[schema]]
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        groups.extend([branch] for branch in all_of if isinstance(branch, dict))
    # Optional fields declare their structure in an `anyOf` branch next to `null`; a mixed union may hold raw text.
    for keyword in ("anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            alternatives = [branch for branch in branches if isinstance(branch, dict) and branch.get("type") != "null"]
            if alternatives:
                groups.append(alternatives)
    return groups


def _field_content_types(ctx: SerializationContext, properties: Mapping[str, object]) -> dict[str, str]:
    """Multipart field names mapped to their content types, declared via `encoding` or defaults."""
    operation = ctx.case.operation
    selected = ctx.case.multipart_content_types or {}
    result: dict[str, str] = {}
    body = operation.get_body_for_media_type(ctx.case.media_type or "multipart/form-data")
    if body is None:
        return result
    for name in body.definition.get("encoding", {}):
        # Without a recorded choice, a part is sent with the first listed media type.
        content_type = selected.get(name) or next(iter(body.get_property_content_types(name)), None)
        if content_type is not None:
            result[name] = content_type
    for name, prop in properties.items():
        # Swagger 2.0 arrays are joined into plain text.
        if name in result or name in body.form_arrays or not isinstance(prop, dict):
            continue
        # Default nested-object / array form-parts to JSON so the wire payload is parsable.
        if _part_declares(prop, _declares_structure):
            result[name] = "application/json"
        # Binary and untyped parts default to bytes; receivers read a part without a media type as text.
        elif _part_declares(prop, _declares_binary) or not _part_declares(prop, lambda part: "type" in part):
            result[name] = "application/octet-stream"
    return result


def _is_already_serialized(value: object) -> bool:
    """Whether the value is already in a form that can be sent as a multipart part."""
    if isinstance(value, (bytes, str, Binary)):
        return True
    if isinstance(value, list):
        return all(isinstance(item, (bytes, str, Binary)) for item in value)
    return False


def _form_properties(ctx: SerializationContext) -> dict[str, Any]:
    """Return the schemas of multipart properties, with `$ref` resolved."""
    body = ctx.case.operation.get_body_for_media_type(ctx.case.media_type or "multipart/form-data")
    return {} if body is None else body.form_properties


def _serialize_part_value(
    ctx: SerializationContext, value: Any, schema: JsonSchemaObject, resource_name: str | None, content_type: str
) -> tuple[Body, str]:
    """Serialize a multipart part value for its content-type, returning the part content and its content-type."""
    if _is_already_serialized(value) or media_types.is_plain_text(content_type):
        # Plain text parts are rendered like fields without an explicit content-type.
        return value, content_type
    main, sub = media_types.parse(content_type)
    if main == "multipart" and isinstance(value, Mapping):
        # A nested multipart document needs its own boundary, which is set in the part content-type.
        boundary = choose_boundary()
        fields = [
            (name, item)
            for name, field in _prepare_form_data(dict(value)).items()
            for item in (field if isinstance(field, list) else [field])
        ]
        content, _ = encode_multipart_formdata(fields, boundary=boundary)
        return content, f"{main}/{sub}; boundary={boundary}"
    pair = REQUESTS_TRANSPORT.get_first_matching_media_type(content_type)
    if pair is None:
        if _holds_bytes(schema):
            # Raw bytes need no serializer, so they go out as they are under any media type, e.g. `image/jpg`.
            return serialize_binary(value), content_type
        if not isinstance(value, list) and "array" in get_types(schema):
            # An array's media type describes its items. A value of another type, e.g. `0` for a list of files,
            # has no items to encode, so it goes out as the text it would have without `encoding`.
            return value, content_type
        raise SerializationNotPossible.for_media_type(content_type)
    _, serializer = pair
    if serializer is xml_serializer:
        # The part is its own XML document, so its root comes from the part schema.
        validator_cls = ctx.case.operation.schema.adapter.jsonschema_validator_cls
        result = serialize_xml_with_schema(value, schema, resource_name=resource_name, validator_cls=validator_cls)
    else:
        result = serializer(ctx, value)
    if "json" in result:
        return json.dumps(result["json"]).encode(), content_type
    data = result.get("data", value)
    if isinstance(data, Mapping):
        # Requests form-encodes a mapping body itself, while a part needs the encoded text.
        return urlencode(_prepare_form_data(dict(data)), doseq=True), content_type
    return data, content_type


def _serialize_form_field(
    ctx: SerializationContext, value: object, schema: JsonSchemaObject, name: str, content_type: str
) -> tuple[object, str]:
    """Serialize a named form field, whose array items are separate parts under the field's media type."""
    if isinstance(value, list):
        # Optional arrays declare the array alone in an `anyOf` branch next to `null`.
        for group in _alternative_groups(schema):
            branch = group[0]
            items = branch.get("items", {})
            if len(group) == 1 and "type" in branch and "array" in get_types(branch) and isinstance(items, dict):
                # The field's media type describes each item, e.g. one JSON document per item.
                return [_serialize_part_value(ctx, item, items, name, content_type)[0] for item in value], content_type
    return _serialize_part_value(ctx, value, schema, name, content_type)


def prepare_multipart_parts(
    ctx: SerializationContext, value: dict[str, Any]
) -> tuple[list | None, dict[str, Any] | None]:
    """Split a form payload into file parts and plain form fields."""
    # Fields are replaced with their wire form; the case body must keep its generated values.
    value = dict(value)
    properties = _form_properties(ctx)
    content_types = _field_content_types(ctx, properties)
    for name, content_type in content_types.items():
        if name in value:
            schema = properties.get(name)
            value[name], content_types[name] = _serialize_form_field(
                ctx, value[name], schema if isinstance(schema, dict) else {}, name, content_type
            )
    multipart = _prepare_form_data(value)
    # Surface auto-discovered per-part content types on the wire; case-level overrides still win.
    selected = {**content_types, **(ctx.case.multipart_content_types or {})}
    return ctx.case.operation.prepare_multipart(multipart, ctx.case.media_type or "multipart/form-data", selected)


@REQUESTS_TRANSPORT.serializer("multipart/form-data", "multipart/mixed")
def multipart_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    if isinstance(value, bytes):
        return {"data": value}
    if isinstance(value, dict):
        files, data = prepare_multipart_parts(ctx, value)
        main, sub = media_types.parse(ctx.case.media_type or "multipart/form-data")
        if not files and not data:
            boundary = choose_boundary()
            content_type = f"{main}/{sub}; boundary={boundary}"
            return {
                "files": None,
                "data": f"--{boundary}--\r\n".encode("latin-1"),
                "headers": {"Content-Type": content_type},
            }
        if sub not in ("form-data", "*"):
            # `requests` labels every encoded body `multipart/form-data`; keep the declared subtype instead.
            prepared = requests.PreparedRequest()
            prepared.prepare_headers(None)
            prepared.prepare_body(data, files)
            content_type = prepared.headers["Content-Type"].replace("multipart/form-data", f"{main}/{sub}", 1)
            return {"data": prepared.body, "headers": {"Content-Type": content_type}}
        return {"files": files, "data": data}
    raw_data, content_type = encode_non_object_multipart(ctx, value)
    return {"data": raw_data, "headers": {"Content-Type": content_type}}


@REQUESTS_TRANSPORT.serializer("application/xml", "text/xml")
def xml_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    return serialize_xml(ctx.case, value)


@REQUESTS_TRANSPORT.serializer("application/x-www-form-urlencoded")
def urlencoded_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    if value is None or isinstance(value, (Mapping, str, bytes)):
        return {"data": value}
    # Out-of-spec non-object bodies (e.g. top-level arrays) ship as JSON-encoded bytes
    # so the request still reaches the server instead of aborting locally.
    return {"data": json.dumps(value).encode("utf-8")}


@REQUESTS_TRANSPORT.serializer("text/plain")
def text_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    if isinstance(value, bytes):
        return {"data": value}
    return {"data": to_wire_text(value).encode("utf8")}


@REQUESTS_TRANSPORT.serializer("application/octet-stream", *MEDIA_TYPE_FILE_SAMPLES)
def binary_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    return {"data": serialize_binary(value)}
