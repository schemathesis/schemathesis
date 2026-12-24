from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypeVar

from schemathesis.core.errors import (
    LoaderError,
    LoaderErrorKind,
    get_request_error_extras,
    get_request_error_message,
    is_read_timeout,
    read_timeout_error,
)
from schemathesis.core.failures import reason_phrase
from schemathesis.core.timing import Instant
from schemathesis.core.transport import DEFAULT_RESPONSE_TIMEOUT, USER_AGENT, has_header

if TYPE_CHECKING:
    import requests


class _SentRequest(Protocol):
    @property
    def url(self) -> str | None: ...  # pragma: no cover


class _SchemaResponse(Protocol):
    @property
    def status_code(self) -> int: ...  # pragma: no cover
    @property
    def request(self) -> _SentRequest: ...  # pragma: no cover


SchemaResponse = TypeVar("SchemaResponse", bound=_SchemaResponse)


def prepare_request_kwargs(kwargs: dict[str, Any]) -> None:
    """Add the default User-Agent unless one is set."""
    headers = kwargs.setdefault("headers", {})
    if not has_header(headers, "User-Agent"):
        kwargs["headers"]["User-Agent"] = USER_AGENT


def handle_request_error(exc: requests.RequestException) -> NoReturn:
    """Re-raise a request error as a `LoaderError`."""
    import requests

    url = exc.request.url if exc.request is not None else None
    if isinstance(exc, requests.exceptions.SSLError):
        kind = LoaderErrorKind.CONNECTION_SSL
    elif isinstance(exc, requests.exceptions.ConnectionError):
        kind = LoaderErrorKind.CONNECTION_OTHER
    else:
        kind = LoaderErrorKind.NETWORK_OTHER
    raise LoaderError(
        message=get_request_error_message(exc),
        kind=kind,
        url=url,
        extras=get_request_error_extras(exc),
    ) from exc


def raise_for_status(response: SchemaResponse) -> SchemaResponse:
    """Raise a `LoaderError` for 4xx and 5xx responses."""
    status_code = response.status_code
    if status_code < 400:
        return response

    reason = reason_phrase(status_code)
    if status_code >= 500:
        message = f"Failed to load schema due to server error (HTTP {status_code} {reason})"
        kind = LoaderErrorKind.HTTP_SERVER_ERROR
    else:
        message = f"Failed to load schema due to client error (HTTP {status_code} {reason})"
        kind = (
            LoaderErrorKind.HTTP_FORBIDDEN
            if status_code == 403
            else LoaderErrorKind.HTTP_NOT_FOUND
            if status_code == 404
            else LoaderErrorKind.HTTP_CLIENT_ERROR
        )
    raise LoaderError(message=message, kind=kind, url=response.request.url, extras=[])


def make_request(func: Callable[..., requests.Response], url: str, **kwargs: Any) -> requests.Response:
    """Call `func`, turning request errors and error statuses into `LoaderError`."""
    import requests

    try:
        response = func(url, **kwargs)
        return raise_for_status(response)
    except requests.RequestException as exc:
        # A body that stops arriving within the timeout is reported like a response that never started.
        if isinstance(exc, requests.exceptions.ConnectionError) and is_read_timeout(exc):
            exc = read_timeout_error(url, kwargs["timeout"])
        handle_request_error(exc)
    except OSError as exc:
        # Possible with certificate errors
        raise LoaderError(message=str(exc), kind=LoaderErrorKind.INVALID_CERTIFICATE, url=url, extras=[]) from None


WAIT_FOR_SCHEMA_INTERVAL = 0.05


class _ServiceUnavailableError(Exception):
    """HTTP 503 during schema load, retried under `wait_for_schema`."""


def load_from_url(
    func: Callable[..., requests.Response],
    *,
    url: str,
    wait_for_schema: float | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Load the schema, retrying connection errors, timeouts and 503s until `wait_for_schema` elapses."""
    import requests

    kwargs.setdefault("timeout", DEFAULT_RESPONSE_TIMEOUT)
    prepare_request_kwargs(kwargs)

    if wait_for_schema is not None:
        max_wait = wait_for_schema

        def _retried(url_: str, **kw: Any) -> requests.Response:
            # Poll at a fixed interval until the schema loads or the wait budget elapses.
            started_at = Instant()
            while True:
                try:
                    response = func(url_, **kw)
                    if response.status_code == 503:
                        raise _ServiceUnavailableError
                    return response
                except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, _ServiceUnavailableError):
                    if started_at.elapsed >= max_wait:
                        raise
                    time.sleep(WAIT_FOR_SCHEMA_INTERVAL)

        try:
            return make_request(_retried, url, **kwargs)
        except _ServiceUnavailableError:
            raise LoaderError(
                message="Failed to load schema due to server error (HTTP 503 Service Unavailable)",
                kind=LoaderErrorKind.HTTP_SERVER_ERROR,
                url=url,
                extras=[],
            ) from None

    return make_request(func, url, **kwargs)


def require_relative_url(url: str) -> None:
    # Deliberately simplistic approach
    if "://" in url or url.startswith("//"):
        raise ValueError("Schema path should be relative for WSGI/ASGI loaders")
