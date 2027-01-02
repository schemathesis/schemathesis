from __future__ import annotations

import copy
import enum
import json
import re
import string
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import chain, product
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeGuard, TypeVar, get_args, overload

from schemathesis.core import NOT_SET
from schemathesis.core.errors import IncorrectUsage, TooDeeplyNested
from schemathesis.core.text import base64_text
from schemathesis.core.version import SCHEMATHESIS_VERSION

T = TypeVar("T")

# Lowercased header name -> values; a list keeps repeated headers like Set-Cookie.
Headers: TypeAlias = dict[str, list[str]]

# Uppercase wire-form HTTP method, as `Case.method` and the public API use it.
HttpMethod: TypeAlias = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "QUERY"]

# Lowercase schema-form HTTP method, as OpenAPI keys operations and `APIOperation.method` holds it.
LowercaseHttpMethod: TypeAlias = Literal["get", "post", "put", "patch", "delete", "head", "options", "trace", "query"]
LOWERCASE_HTTP_METHODS: frozenset[LowercaseHttpMethod] = frozenset(get_args(LowercaseHttpMethod))
# Methods that must not change server state.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
# Statuses for rejected credentials: gateways and frameworks whose first auth scheme has no challenge respond with 403.
AUTH_REJECTION_STATUSES = frozenset({401, 403})
# Statuses for a resource that does not exist: never known to the server, or deleted.
MISSING_RESOURCE_STATUSES = frozenset({404, 410})


def is_lowercase_http_method(value: str) -> TypeGuard[LowercaseHttpMethod]:
    """Narrow a string to `LowercaseHttpMethod` when it matches a supported lowercase method."""
    return value in LOWERCASE_HTTP_METHODS


# OpenAPI status code key: `"200"`, `"2XX"` or `"default"`.
StatusCodePattern: TypeAlias = str


if TYPE_CHECKING:
    import httpx
    import httpx2
    import requests
    from werkzeug.test import TestResponse

    from schemathesis.generation.overrides import Override

USER_AGENT = f"schemathesis/{SCHEMATHESIS_VERSION}"
DEFAULT_RESPONSE_TIMEOUT = 10
# Enough events to check a stream's shape, without waiting out the timeout on endless ones
DEFAULT_MAX_STREAM_EVENTS = 20
_LINE_BREAK_RE = re.compile(rb"\r\n|\r|\n")
# Two line breaks in a row end an event
_EVENT_END_RE = re.compile(rb"(?:\r\n|\r|\n)(?:\r\n|\r|\n)")
_UTF8_BOM = b"\xef\xbb\xbf"
# Marks a `requests.Response` whose event stream was cut short, until it becomes a `Response`
STREAM_CUT_SHORT_ATTRIBUTE = "_schemathesis_stream_cut_short"
# Marks the error of a request that got no response because the server, up before, accepts no connections
SERVER_GONE_ATTRIBUTE = "_schemathesis_server_gone"
APP_EXCEPTION_ATTRIBUTE = "_schemathesis_app_exception"


def find_header(headers: Iterable[tuple[str, T]], name: str) -> T | None:
    """Value of the first header called `name`, ignoring case; `None` without one."""
    lowered = name.lower()
    return next((value for key, value in headers if key.lower() == lowered), None)


def has_header(headers: Iterable[str], name: str) -> bool:
    """Whether `headers` names contain `name`, ignoring case."""
    lowered = name.lower()
    return any(key.lower() == lowered for key in headers)


def split_cookie_pairs(header: str) -> list[tuple[str, str, str]]:
    """Name, `=` and value of each part of a `Cookie` header, as written; a part without `=` is all name."""
    return [part.partition("=") for part in header.split(";")]


def split_cookie_header(value: object) -> dict[str, str] | None:
    """Cookies of a `Cookie` header, as written; `None` if it is not a list of differently named `name=value` pairs."""
    if not isinstance(value, str):
        return None
    cookies: dict[str, str] = {}
    for name, separator, cookie_value in split_cookie_pairs(value):
        name = name.strip()
        if separator and name and name not in cookies:
            cookies[name] = cookie_value.strip()
        elif separator or name:
            return None
    return cookies or None


def response_content_type(response: Response) -> str | None:
    """The first `Content-Type` value of a response, or `None` when it has no such header."""
    values = response.headers.get("content-type")
    return values[0] if values else None


def never_has_body(method: str, status_code: int) -> bool:
    """Whether HTTP forbids a body in such a response, whatever content the schema declares."""
    return method.upper() == "HEAD" or status_code in (204, 304)


def read_event_stream(
    chunks: Iterable[bytes], timeout: float | tuple[float, float] | None, max_events: int = DEFAULT_MAX_STREAM_EVENTS
) -> tuple[bytes, bool]:
    """Read an event stream until it ends, sends `max_events` events or `timeout` seconds pass.

    Returns the content and whether the stream was cut short; `chunks` raises `TimeoutError` on a silent stream.
    """
    # A `(connect, read)` pair limits the stream by its read half
    if isinstance(timeout, tuple):
        timeout = timeout[1]
    deadline = time.monotonic() + (timeout or DEFAULT_RESPONSE_TIMEOUT)
    buffer = EventStreamBuffer(max_events)
    try:
        for chunk in chunks:
            if buffer.feed(chunk) or time.monotonic() >= deadline:
                return buffer.complete_events, True
    except TimeoutError:
        return buffer.complete_events, True
    return bytes(buffer.content), False


@dataclass(slots=True)
class RequestSettings:
    """Timeout, TLS and proxy settings for requests to the API under test."""

    # `None` leaves the choice to the caller: WSGI apps run without a timeout, other transports use the default.
    timeout: float | int | None
    verify: bool | str | None
    cert: str | tuple[str, str] | None
    proxy: str | None

    @property
    def network_timeout(self) -> float | int:
        """Timeout for requests sent over the network, where none would let a request hang forever."""
        return DEFAULT_RESPONSE_TIMEOUT if self.timeout is None else self.timeout

    @property
    def proxies(self) -> dict[str, str] | None:
        return None if self.proxy is None else {"all": self.proxy}


class EventStreamBuffer:
    """Event stream bytes, with the end of the last complete event tracked as they arrive."""

    __slots__ = ("content", "max_events", "_events", "_end")

    def __init__(self, max_events: int) -> None:
        self.content = bytearray()
        self.max_events = max_events
        # Events that contain data; comments and metadata-only blocks are not events
        self._events = 0
        self._end = 0

    def feed(self, chunk: bytes) -> bool:
        """Add a chunk; `True` once `max_events` events are complete."""
        self.content += chunk
        for match in _EVENT_END_RE.finditer(self.content, self._end):
            block = self.content[self._end : match.start()]
            self._end = match.end()
            if _has_data_line(block.removeprefix(_UTF8_BOM)):
                self._events += 1
                if self._events >= self.max_events:
                    return True
        return False

    @property
    def complete_events(self) -> bytes:
        """Content without the event still arriving when the stream was cut short."""
        return bytes(self.content[: self._end])


def _has_data_line(block: bytes | bytearray) -> bool:
    return any(line == b"data" or line.startswith(b"data:") for line in _LINE_BREAK_RE.split(block))


def decode_lossy(content: bytes, encoding: str | None) -> str:
    """Decode bytes as text, never raising: replace undecodable bytes, fall back to UTF-8 on an unknown or broken codec."""
    try:
        return content.decode(encoding or "utf-8", errors="replace")
    except (LookupError, ValueError):
        # `LookupError`: unknown codec; `ValueError`: broken codec name (e.g. embedded NUL) or a codec
        # like `undefined` that raises even with errors="replace" (`UnicodeError` is a `ValueError`).
        return content.decode("utf-8", errors="replace")


def load_json(content: str | bytes) -> Any:
    """Parse JSON, raising `TooDeeplyNested` for documents beyond the nesting limit of the Python version in use."""
    try:
        return json.loads(content)
    except RecursionError as exc:
        raise TooDeeplyNested("JSON is nested too deeply to parse") from exc


def load_json_lossy(content: bytes, encoding: str | None) -> Any:
    """Parse JSON from raw bytes, keeping stdlib BOM/UTF-16/32 detection; a lying charset falls back to lossy text."""
    try:
        return load_json(content)
    except UnicodeDecodeError:
        return load_json(decode_lossy(content, encoding))


def parse_set_cookie(headers: Iterable[str]) -> dict[str, str]:
    """Cookie names and values from `Set-Cookie` headers, read as leniently as an HTTP client's cookie jar."""
    cookies: dict[str, str] = {}
    for header in headers:
        # Attributes after the first `;` describe the cookie and are never cookies themselves.
        name, separator, value = header.split(";", 1)[0].partition("=")
        name = name.strip()
        if separator and name:
            cookies[name] = value.strip()
    return cookies


def prepare_urlencoded(data: Any) -> Any:
    if isinstance(data, list):
        output = []
        for item in data:
            if isinstance(item, dict):
                for key, value in item.items():
                    output.append((key, value))
            else:
                output.append((item, "arbitrary-value"))
        return output
    return data


class StatusClass(enum.Enum):
    """What a response status says about the call, whatever protocol sent it."""

    SUCCESS = "success"
    REDIRECT = "redirect"
    # A client error no class below describes.
    CLIENT_ERROR = "client_error"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    CONFLICT = "conflict"
    RATE_LIMITED = "rate_limited"
    # The server failed while handling the request.
    INTERNAL_ERROR = "internal_error"
    # The server does not implement what the request asks for.
    NOT_IMPLEMENTED = "not_implemented"
    # A server error no class above describes, e.g. an unavailable upstream.
    SERVER_ERROR = "server_error"
    # An informational status or one outside the protocol's range.
    OTHER = "other"

    @property
    def is_client_error(self) -> bool:
        return self in _CLIENT_ERRORS

    @property
    def is_auth_failure(self) -> bool:
        return self in (StatusClass.UNAUTHENTICATED, StatusClass.FORBIDDEN)

    @property
    def is_server_error(self) -> bool:
        return self in (StatusClass.INTERNAL_ERROR, StatusClass.NOT_IMPLEMENTED, StatusClass.SERVER_ERROR)


_CLIENT_ERRORS = frozenset(
    {
        StatusClass.CLIENT_ERROR,
        StatusClass.UNAUTHENTICATED,
        StatusClass.FORBIDDEN,
        StatusClass.NOT_FOUND,
        StatusClass.METHOD_NOT_ALLOWED,
        StatusClass.CONFLICT,
        StatusClass.RATE_LIMITED,
    }
)
# Status class -> the HTTP status that names it.
HTTP_STATUS_CODES_BY_CLASS = {
    StatusClass.UNAUTHENTICATED: 401,
    StatusClass.FORBIDDEN: 403,
    StatusClass.NOT_FOUND: 404,
    StatusClass.METHOD_NOT_ALLOWED: 405,
    StatusClass.CONFLICT: 409,
    StatusClass.RATE_LIMITED: 429,
    StatusClass.INTERNAL_ERROR: 500,
    StatusClass.NOT_IMPLEMENTED: 501,
}
_HTTP_STATUS_CLASSES = {
    **{code: status_class for status_class, code in HTTP_STATUS_CODES_BY_CLASS.items()},
    **dict.fromkeys(MISSING_RESOURCE_STATUSES, StatusClass.NOT_FOUND),
}


def http_status_class(status_code: int) -> StatusClass:
    status_class = _HTTP_STATUS_CLASSES.get(status_code)
    if status_class is not None:
        return status_class
    if is_success_status(status_code):
        return StatusClass.SUCCESS
    if 300 <= status_code < 400:
        return StatusClass.REDIRECT
    if 400 <= status_code < 500:
        return StatusClass.CLIENT_ERROR
    if 500 <= status_code < 600:
        return StatusClass.SERVER_ERROR
    return StatusClass.OTHER


def status_label(status_code: int, status_name: Callable[[int], str | None]) -> str:
    """The protocol's name for a status, or the bare code when the code alone says it."""
    name = status_name(status_code)
    return str(status_code) if name is None else name


class CallOutcome(enum.Enum):
    """What an API did with a request containing positive test data."""

    ACCEPTED = "accepted"
    # Well-formed, but the addressed resource does not exist.
    UNREACHABLE = "unreachable"
    # Well-formed, but at odds with the current state of the resource, e.g. a duplicate of a unique value.
    CONFLICT = "conflict"
    # Refused on the data itself.
    REJECTED = "rejected"
    # Says nothing about whether the data was acceptable, e.g. an auth failure or a server error.
    UNINFORMATIVE = "uninformative"
    # The server does not serve the operation at this address, whatever the data.
    NOT_SERVED = "not_served"


def is_success_status(status_code: int) -> bool:
    return 200 <= status_code < 300


def is_uninformative_status(status_code: int) -> bool:
    """Whether a response status says nothing about the data the request sent.

    Auth failures, rate limiting and server errors depend on the sender, the request rate and server health.
    """
    return status_code in (401, 403, 429) or status_code >= 500


class Response:
    """Response from any transport (HTTP, ASGI, WSGI or gRPC) in one shape."""

    status_code: int
    """Status code in the protocol's own numbering (e.g., HTTP 404, gRPC 5)."""
    headers: Headers
    """Headers, or gRPC metadata, with lowercase keys and list values."""
    content: bytes
    """Raw response body as bytes, or its leading bytes when the body was kept only in part."""
    content_size: int
    """Size of the body the server sent, which exceeds `len(content)` for a partially kept body."""
    request: requests.PreparedRequest
    """The request that generated this response."""
    elapsed: float
    """Response time in seconds."""
    verify: bool
    """Whether TLS verification was enabled for the request."""
    message: str
    """Status text (e.g., "Not Found" for HTTP, "NOT_FOUND" for gRPC)."""
    http_version: str
    """HTTP version the response arrived over (e.g., "1.1", or "2" for gRPC)."""
    encoding: str | None
    """Character encoding for text content, if detected."""
    stream_cut_short: bool
    """Whether an event stream was read only up to `max-stream-events` or the request timeout."""
    _override: Override | None
    # Whether the request sent credentials the caller passed as `auth` or `session.auth`.
    _explicit_auth: bool
    # Query the case was sent with, next to the one in the base URL; `None` if there was none or it is not known.
    _query: Mapping[str, Any] | str | None
    # Turns `content` into display text for failure output, for bodies that are not text.
    render_content: Callable[[bytes], str | None] | None
    # Replaces "[<code>] <reason>" in failure output, for responses whose status is not an HTTP status.
    status_line: str | None
    # What an in-process application raised while it handled the request.
    app_exception: BaseException | None

    __slots__ = (
        "status_code",
        "headers",
        "content",
        "content_size",
        "request",
        "elapsed",
        "verify",
        "_deserialized",
        "message",
        "http_version",
        "encoding",
        "stream_cut_short",
        "_encoded_body",
        "_override",
        "_explicit_auth",
        "_query",
        "render_content",
        "status_line",
        "app_exception",
    )

    def __init__(
        self,
        status_code: int,
        headers: Mapping[str, list[str]],
        content: bytes,
        request: requests.PreparedRequest,
        elapsed: float,
        verify: bool,
        message: str = "",
        http_version: str = "1.1",
        encoding: str | None = None,
        content_size: int | None = None,
        stream_cut_short: bool = False,
        _override: Override | None = None,
        _explicit_auth: bool = False,
        _query: Mapping[str, Any] | str | None = None,
        render_content: Callable[[bytes], str | None] | None = None,
        status_line: str | None = None,
        app_exception: BaseException | None = None,
    ):
        self.status_code = status_code
        self.headers = {key.lower(): value for key, value in headers.items()}
        assert all(isinstance(v, list) for v in headers.values())
        self.content = content
        self.content_size = content_size if content_size is not None else len(content or b"")
        self.request = request
        self.elapsed = elapsed
        self.verify = verify
        self._deserialized = NOT_SET
        self._encoded_body: str | None = None
        self.message = message
        self.http_version = http_version
        self.encoding = encoding
        self.stream_cut_short = stream_cut_short
        self._override = _override
        self._explicit_auth = _explicit_auth
        self._query = _query
        self.render_content = render_content
        self.status_line = status_line
        self.app_exception = app_exception

    @overload
    @classmethod
    def from_any(cls, response: Response) -> Response: ...  # pragma: no cover
    @overload
    @classmethod
    def from_any(
        cls, response: httpx.Response | httpx2.Response | requests.Response | TestResponse
    ) -> Response: ...  # pragma: no cover
    @classmethod
    def from_any(
        cls, response: Response | httpx.Response | httpx2.Response | requests.Response | TestResponse
    ) -> Response:
        # Fast path for already-converted responses; avoids importing the optional transports.
        if isinstance(response, Response):
            return response

        import requests
        from werkzeug.test import TestResponse

        if isinstance(response, requests.Response):
            return Response.from_requests(response, verify=True)
        if isinstance(response, TestResponse):
            return Response.from_wsgi(response)
        # `httpx` / `httpx2` are optional; they are only needed to recognize their own response types.
        try:
            import httpx
        except ImportError:
            pass
        else:
            if isinstance(response, httpx.Response):
                return Response.from_httpx(response, verify=True)
        try:
            import httpx2
        except ImportError:
            pass
        else:
            if isinstance(response, httpx2.Response):
                return Response.from_httpx2(response, verify=True)
        raise IncorrectUsage(
            f"Unsupported response type: `{type(response).__name__}`. Expected one of: `requests.Response`, "
            "`httpx.Response`, `httpx2.Response`, `werkzeug.test.TestResponse` or `schemathesis.Response`."
        )

    @classmethod
    def from_requests(
        cls,
        response: requests.Response,
        verify: bool,
        _override: Override | None = None,
        _explicit_auth: bool = False,
        _query: Mapping[str, Any] | str | None = None,
    ) -> Response:
        raw = response.raw
        raw_headers = raw.headers if raw is not None else {}
        headers = {name: response.raw.headers.getlist(name) for name in raw_headers}
        # Mirrors HTTP version detection in `http.client`
        version = raw.version if raw is not None else 10
        http_version = "1.0" if version == 10 else "1.1"
        return Response(
            status_code=response.status_code,
            headers=headers,
            content=response.content,
            request=response.request,
            elapsed=response.elapsed.total_seconds(),
            message=response.reason,
            encoding=response.encoding,
            http_version=http_version,
            verify=verify,
            stream_cut_short=getattr(response, STREAM_CUT_SHORT_ATTRIBUTE, False),
            _override=_override,
            _explicit_auth=_explicit_auth,
            _query=_query,
            app_exception=getattr(response, APP_EXCEPTION_ATTRIBUTE, None),
        )

    @classmethod
    def from_httpx(cls, response: httpx.Response, verify: bool) -> Response:
        return cls.from_httpx_like(response, verify)

    @classmethod
    def from_httpx2(cls, response: httpx2.Response, verify: bool) -> Response:
        return cls.from_httpx_like(response, verify)

    @classmethod
    def from_httpx_like(cls, response: Any, verify: bool) -> Response:
        import requests

        request = requests.Request(
            method=response.request.method,
            # The URL already contains the query string.
            url=str(response.request.url),
            headers=dict(response.request.headers),
            data=response.request.content,
        ).prepare()
        headers: Headers = {}
        for name, value in response.headers.multi_items():
            headers.setdefault(name, []).append(value)
        return Response(
            status_code=response.status_code,
            headers=headers,
            content=response.content,
            request=request,
            elapsed=response.elapsed.total_seconds(),
            message=response.reason_phrase,
            encoding=response.encoding,
            http_version=response.http_version.removeprefix("HTTP/"),
            verify=verify,
        )

    @classmethod
    def from_wsgi(cls, response: TestResponse) -> Response:
        import http.client

        import requests

        reason = http.client.responses.get(response.status_code, "Unknown")
        data = response.get_data()
        # Werkzeug < 3.0 has a `charset` attribute; newer versions always use UTF-8
        encoding = response.mimetype_params.get("charset", getattr(response, "charset", "utf-8"))
        request = requests.Request(
            method=response.request.method,
            # The URL already contains the query string.
            url=str(response.request.url),
            headers=dict(response.request.headers),
            # Request body is not available
            data=b"",
        ).prepare()
        return Response(
            status_code=response.status_code,
            headers={name: response.headers.getlist(name) for name in response.headers.keys()},  # noqa: SIM118
            content=data,
            request=request,
            # Elapsed time is not available
            elapsed=0.0,
            message=reason,
            encoding=encoding,
            http_version="1.1",
            verify=False,
        )

    @property
    def text(self) -> str:
        """Decode response content as text using the detected or default encoding."""
        return self.content.decode(self.encoding or "utf-8")

    def text_lossy(self) -> str:
        """Decode like `text` but never raise: replace undecodable bytes, fall back to UTF-8 on an unknown charset."""
        return decode_lossy(self.content, self.encoding)

    def json(self) -> Any:
        """Parse response content as JSON.

        Returns:
            Parsed JSON data (dict, list, or primitive types)

        Raises:
            json.JSONDecodeError: If content is not valid JSON
            ValueError: If content is nested too deeply to parse

        """
        if self._deserialized is NOT_SET:
            rendered = self.render_content(self.content) if self.render_content is not None else None
            self._deserialized = load_json(rendered if rendered is not None else self.text)
        return self._deserialized

    def clear_cache(self) -> None:
        """Drop the parsed-JSON cache so it doesn't pin memory after checks finish."""
        self._deserialized = NOT_SET

    def truncated(self, limit: int) -> Response:
        """A copy keeping at most `limit` bytes of the body; `body_size` still reports the full size."""
        response = copy.copy(self)
        response.content = self.content[:limit] if self.content else self.content
        # Values derived from the full body must not leak into the copy.
        response._deserialized = NOT_SET
        response._encoded_body = None
        return response

    @property
    def is_truncated(self) -> bool:
        """Whether `content` holds only a prefix of the body the server sent."""
        return len(self.content or b"") < self.content_size

    @property
    def body_size(self) -> int | None:
        """Size of response body in bytes, or None if no content."""
        return self.content_size or None

    @property
    def encoded_body(self) -> str | None:
        """Base64-encoded response body for binary-safe serialization."""
        if self._encoded_body is None and self.content:
            self._encoded_body = base64_text(self.content)
        return self._encoded_body


_STATUS_CODE_CHARACTERS = frozenset(string.digits + "X")


def expand_status_code(status_code: StatusCodePattern | int) -> list[int]:
    """Concrete codes for a pattern like `200` or `2XX`; `[]` for any other key, `default` included."""
    pattern = str(status_code).upper()
    # A response key is arbitrary text, and one that is not a code pattern describes no response.
    if not 0 < len(pattern) <= 3 or any(char not in _STATUS_CODE_CHARACTERS for char in pattern):
        return []
    chars = [list(string.digits) if digit == "X" else [digit] for digit in pattern]
    return [int("".join(expanded)) for expanded in product(*chars)]


def expand_status_codes(status_codes: Sequence[StatusCodePattern]) -> frozenset[int]:
    return _expand_status_codes(tuple(status_codes))


# Checks expand the same configured patterns for every response.
@lru_cache(maxsize=64)
def _expand_status_codes(status_codes: tuple[StatusCodePattern, ...]) -> frozenset[int]:
    return frozenset(chain.from_iterable(expand_status_code(code) for code in status_codes))


def status_code_matches(pattern: StatusCodePattern, response_code: int) -> bool:
    """True if `response_code` matches an OpenAPI status code pattern like `200`, `2XX` or `default`."""
    return pattern == str(response_code) or pattern == "default" or response_code in expand_status_code(pattern)


# RESTful execution priority: producers (0) before readers (1); deleters/others last (2).
_RESTFUL_METHOD_PRIORITY = {
    "POST": 0,
    "PUT": 0,
    "GET": 1,
    "PATCH": 1,
    "HEAD": 1,
    "OPTIONS": 1,
    "QUERY": 1,
}


def restful_method_priority(method: str) -> int:
    return _RESTFUL_METHOD_PRIORITY.get(method.upper(), 2)
