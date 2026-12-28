from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, nullcontext
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit, urlunsplit

from typing_extensions import override

from schemathesis.auths import replaceable_login_cookies
from schemathesis.core import Body, NotSet, media_types
from schemathesis.core.app_output import inside_application
from schemathesis.core.rate_limit import ratelimit
from schemathesis.core.timing import Instant
from schemathesis.core.transforms import to_wire_text
from schemathesis.core.transport import Response, has_header, read_event_stream
from schemathesis.generation.case import Case
from schemathesis.generation.overrides import Override
from schemathesis.python import wsgi
from schemathesis.transport import BaseTransport, SerializationContext
from schemathesis.transport.prepare import (
    BODY_KWARGS,
    body_with_credentials,
    drops_auth,
    get_header_cookies,
    get_removed_cookies,
    get_session_params,
    is_form_data,
    is_sent_as,
    normalize_base_url,
    normalize_params,
    prepare_cookies,
    prepare_path,
    prepare_url,
    replaces_body,
    serialize_body,
    serialize_cookies,
)
from schemathesis.transport.request_values import RequestValues, choose_request_values
from schemathesis.transport.requests import (
    REQUESTS_TRANSPORT,
    encode_non_object_multipart,
    merge_params_override,
    prepare_multipart_parts,
    prepare_query,
)
from schemathesis.transport.serialization import Binary, serialize_binary

if TYPE_CHECKING:
    from collections.abc import Iterable

    import requests
    import werkzeug


def _is_raw_multipart(media_type: str, payload: object) -> bool:
    """Whether a multipart payload is passed through as-is instead of being encoded into form parts."""
    return media_types.is_multipart(media_type) and isinstance(payload, (str, bytes))


def _authenticate(
    case: Case,
    auth: Callable[[requests.PreparedRequest], requests.PreparedRequest] | tuple[str, str],
    data: dict[str, Any],
) -> requests.PreparedRequest:
    """Apply a `requests` auth to the request in `data`; handshake auths need a network round-trip and change nothing.

    Returns the request as the auth left it.
    """
    import requests
    from werkzeug.test import EnvironBuilder

    # Auths read the body as it is sent, so it is encoded before them.
    body = {name: data.pop(name) for name in ("data", "json", "content_type") if name in data}
    environ = EnvironBuilder(method=case.method, headers=data["headers"], **body).get_environ()

    prepared = requests.PreparedRequest()
    url = data.get("base_url", f"http://{wsgi.HOST}") + data["path"]
    prepared.prepare(method=case.method, url=url, params=data["query_string"])
    prepared.headers = requests.structures.CaseInsensitiveDict(data["headers"])
    if "CONTENT_TYPE" in environ:
        prepared.headers["Content-Type"] = environ["CONTENT_TYPE"]
    prepared.body = environ["wsgi.input"].read() or None
    original_url = prepared.url
    prepared.prepare_auth(auth)

    data["headers"] = dict(prepared.headers)
    data["data"] = prepared.body
    if prepared.url != original_url:
        data["query_string"] = urlsplit(cast("str", prepared.url)).query
    return prepared


def _merge_session_params(
    params: Mapping[str, Any] | str | None, session_params: Mapping[str, Any]
) -> Mapping[str, Any] | str:
    """`params` of a request over the ones of its session, as network transports send them."""
    if isinstance(params, str):
        return params
    return {name: value for name, value in {**session_params, **(params or {})}.items() if value is not None}


def _prepend_query(url_query: str, params: Any) -> str:
    """Query string that network transports send for a URL with `url_query` and separate `params`."""
    import requests

    prepared = requests.PreparedRequest()
    prepared.prepare_url(f"http://{wsgi.HOST}/?{url_query}", params)
    return urlsplit(cast("str", prepared.url)).query


def _without_none(headers: Mapping[str, Any]) -> dict[str, Any]:
    # Werkzeug sends `None` as the text "None"; other transports drop such headers.
    return {name: value for name, value in headers.items() if value is not None}


def _encode_form(files: Any, data: Any) -> tuple[bytes | str, str]:
    """Body and its content type, as network transports send form fields in `data` and `files`."""
    import requests

    prepared = requests.PreparedRequest()
    prepared.headers = requests.structures.CaseInsensitiveDict()
    prepared.prepare_body(data, files)
    return cast("bytes | str", prepared.body), prepared.headers["Content-Type"]


def _encode_multipart_fields(data: Any) -> tuple[bytes, str]:
    """Multipart body and its content type for form fields in `data`; network transports need `files` to send one."""
    from werkzeug.test import EnvironBuilder

    environ = EnvironBuilder(
        method="POST", data=normalize_params(data), content_type="multipart/form-data"
    ).get_environ()
    return environ["wsgi.input"].read(), environ["CONTENT_TYPE"]


class WSGITransport(BaseTransport["werkzeug.Client"]):
    @override
    def serialize_case(self, case: Case, **kwargs: Any) -> dict[str, Any]:
        return self.serialize_with_values(case, choose_request_values(case, headers=kwargs.get("headers")), kwargs)

    def serialize_with_values(self, case: Case, values: RequestValues, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Prepare the case for sending with the already chosen `values`."""
        params_override = kwargs.get("params")
        session_params = kwargs.get("session_params")
        base_url = kwargs.get("base_url")

        final_headers = values.headers.copy()

        media_type = case.media_type

        serializer = None
        if not isinstance(case.body, NotSet) and media_type is not None:
            media_type, serializer = self._resolve_serializer(media_type)

        extra = serialize_body(case, serializer, kwargs)

        # A raw multipart payload has no boundary, so declaring it multipart would make it unparsable.
        # The same goes for a body the caller passes: one that is multipart comes with its own header.
        if (
            media_type
            and not isinstance(case.body, NotSet)
            and is_sent_as(media_type, kwargs)
            and not _is_raw_multipart(media_type, extra.get("data"))
            and not (media_types.is_multipart(media_type) and replaces_body(kwargs))
        ):
            final_headers.setdefault("Content-Type", media_type)

        url = urlsplit(prepare_url(case, base_url))
        path = case.operation.schema.get_full_path(prepare_path(case.path, case.path_parameters))
        data = {
            "method": case.method,
            # Werkzeug rejects a query in the path next to `query_string`.
            "path": path.partition("?")[0],
            # Convert to regular dict for Werkzeug compatibility
            "headers": _without_none(final_headers),
            "query_string": prepare_query(case),
            **extra,
        }

        if base_url is not None:
            # Werkzeug reads a path in its `base_url` as the mount point, so it only gets the origin.
            data["path"] = url.path
            data["base_url"] = urlunsplit((url.scheme, url.netloc, "", "", ""))

        if params_override is not None:
            merge_params_override(data, "query_string", params_override)
        if session_params:
            data["query_string"] = _merge_session_params(data["query_string"], session_params)

        if url.query:
            data["query_string"] = _prepend_query(url.query, data["query_string"])

        return data

    @override
    def send(
        self,
        case: Case,
        *,
        session: werkzeug.Client | requests.Session | None = None,
        **kwargs: Any,
    ) -> Response:
        with inside_application():
            return self._send(case, session=session, **kwargs)

    def _send(
        self,
        case: Case,
        *,
        session: werkzeug.Client | requests.Session | None,
        **kwargs: Any,
    ) -> Response:
        import requests

        # Werkzeug clients have no headers of their own.
        network_session = session if isinstance(session, requests.Session) else None
        values = choose_request_values(case, session=network_session, headers=kwargs.pop("headers", None))
        params = kwargs.pop("params", None)
        cookies = kwargs.pop("cookies", None)
        timeout = kwargs.pop("timeout", None)
        # Socket-level settings have no in-process equivalent.
        for name in ("max_redirects", "verify", "cert", "proxies"):
            kwargs.pop(name, None)
        auth = None
        session_params: dict[str, Any] = {}
        if isinstance(session, requests.Session):
            # A network session still configures the call, but the application is reached in-process.
            # The session's own cookies go out unless the case sets or leaves out the same ones.
            own_cookies = {*(serialize_cookies(case) or {}), *get_removed_cookies(case)}
            own_cookies.difference_update(replaceable_login_cookies(case))
            own_cookies.update(get_header_cookies(case, values.added_headers) or {})
            session_cookies = {
                name: value for name, value in session.cookies.get_dict().items() if name not in own_cookies
            }
            cookies = {**session_cookies, **(cookies or {})}
            auth = None if drops_auth(kwargs) else session.auth
            if isinstance(session.params, Mapping):
                session_params = get_session_params(case, session.params)
            session = None
        application = kwargs.pop("app")
        base_url = normalize_base_url(kwargs.pop("base_url", None), host=wsgi.HOST)

        # Passed on like a body of the caller, so the reported request has the credentials that were sent.
        kwargs.update(body_with_credentials(case, kwargs))
        files = None
        if "files" in kwargs:
            files = kwargs.pop("files")
            # Without files, `data` still replaces the generated body.
            kwargs.setdefault("data", None)
        if files or is_form_data(kwargs.get("data")):
            declared = values.headers.get("Content-Type")
            is_multipart = media_types.is_multipart(declared)
            # Encoded once: file objects can be read only one time, and the reported request needs the same body.
            if is_multipart and not files:
                kwargs["data"], content_type = _encode_multipart_fields(kwargs["data"])
            else:
                kwargs["data"], content_type = _encode_form(files, kwargs["data"])
            kwargs.pop("json", None)
            if declared is None or is_multipart:
                values.headers["Content-Type"] = content_type

        body = {key: kwargs[key] for key in BODY_KWARGS if key in kwargs}
        data = self.serialize_with_values(
            case, values, {"params": params, "base_url": base_url, "session_params": session_params, **body}
        )
        data.update({key: value for key, value in kwargs.items() if key not in data})

        removed_headers = values.left_out_headers
        header_cookies = get_header_cookies(case, values.added_headers)
        if header_cookies is not None:
            removed_headers = [*removed_headers, "Cookie"]
        data["headers"] = {
            name: value for name, value in data["headers"].items() if not has_header(removed_headers, name)
        }
        is_authorization_excluded = has_header(removed_headers, "Authorization")
        # The passed auth takes precedence over the one of the case, then the session, as it does for network calls.
        applied_auth = None if is_authorization_excluded else case._auth or auth
        passed_auth = kwargs.get("auth")
        # The test client itself accepts werkzeug's own `Authorization`.
        if isinstance(passed_auth, tuple) or callable(passed_auth):
            applied_auth = data.pop("auth")
        authenticated = _authenticate(case, applied_auth, data) if applied_auth is not None else None

        # The test client replaces a `Cookie` header with its own cookies, so one sent as written needs it to have none
        is_cookie_header_sent = session is None and has_header(data["headers"], "Cookie")
        client = session or wsgi.get_client(application, use_cookies=not is_cookie_header_sent)
        raise_app_exceptions = case.operation.schema.raise_app_exceptions
        passed_cookies = cookies or {}
        chosen_cookies = {**(header_cookies or {}), **passed_cookies}
        case_cookies = serialize_cookies(case) or {}
        host = _cookie_host(data)
        if session is not None:
            # A login kept in the client goes out instead of a generated one.
            for name in replaceable_login_cookies(case):
                if session.get_cookie(name, domain=host) is not None:
                    case_cookies.pop(name, None)
        cookies = prepare_cookies({**case_cookies, **chosen_cookies})

        config = case.operation.schema.config
        rate_limit = config.rate_limit_for(operation=case.operation)

        with (
            _capture_server_exception(application) as captured,
            nullcontext()
            if is_cookie_header_sent
            else cookie_handler(client, cookies, get_removed_cookies(case), host),
            ratelimit(rate_limit, config.base_url),
        ):
            data["environ_overrides"] = {**(data.get("environ_overrides") or {}), _CAPTURED_EXCEPTION_KEY: captured}
            started_at = Instant()
            try:
                response = client.open(**data)
            except (Exception, SystemExit) as exc:
                if raise_app_exceptions:
                    raise
                # A server would respond with an error; the application left that to its caller
                captured.exception = exc
                response = wsgi.get_client(_internal_server_error).open(**data)
            elapsed = started_at.elapsed

        if captured.exception is not None and raise_app_exceptions:
            raise captured.exception

        if session is not None:
            # The client's own cookies go out next to the ones set for this call.
            client_cookies = {name: value for name, value in response.request.cookies.items() if name not in cookies}
            passed_cookies = {**client_cookies, **passed_cookies}
            cookies = {**client_cookies, **cookies}

        requests_kwargs = REQUESTS_TRANSPORT.serialize_with_values(
            case,
            values,
            {
                "base_url": base_url or normalize_base_url(case.operation.base_url, host=wsgi.HOST),
                "params": params,
                "cookies": cookies,
                **body,
            },
        )
        if session_params:
            requests_kwargs["params"] = _merge_session_params(requests_kwargs["params"], session_params)
        # The reported request is the one sent, with the caller's body rather than the generated one.
        requests_kwargs.update(body)
        requests_kwargs["headers"] = _without_none(requests_kwargs["headers"])
        if authenticated is not None:
            # Auths can add a new token each time, so the one that was sent is reported.
            requests_kwargs = {
                "method": case.method,
                "url": authenticated.url,
                "headers": authenticated.headers,
                "cookies": requests_kwargs["cookies"],
                "data": authenticated.body,
            }

        response_headers: dict[str, list[str]] = {}
        for name, value in response.headers:
            response_headers.setdefault(name.lower(), []).append(value)

        if media_types.is_sse(response.content_type):
            # An event stream may never end; stop reading once the request timeout passes in total.
            content, stream_cut_short = read_event_stream(
                # A WSGI application iterates over bytes.
                cast("Iterable[bytes]", response.response),
                timeout or config.request_timeout_for(operation=case.operation),
                config.max_stream_events_for(operation=case.operation),
            )
            response.close()
        else:
            content = response.get_data()
            stream_cut_short = False

        return Response(
            status_code=response.status_code,
            headers=response_headers,
            content=content,
            request=requests.Request(**requests_kwargs).prepare(),
            elapsed=elapsed,
            message=response.status.partition(" ")[2],
            encoding=response.mimetype_params.get("charset"),
            verify=False,
            stream_cut_short=stream_cut_short,
            _override=Override.from_send_kwargs(
                {"headers": values.added_headers, "params": params, "cookies": passed_cookies}
            ),
            _explicit_auth=kwargs.get("auth") is not None or (auth is not None and not is_authorization_excluded),
            app_exception=captured.exception,
        )


def _internal_server_error(environ: dict[str, object], start_response: Callable[..., object]) -> list[bytes]:
    start_response("500 INTERNAL SERVER ERROR", [("Content-Type", "text/plain")])
    return [b"Internal Server Error"]


# WSGI environment entry that tells which call a request belongs to.
_CAPTURED_EXCEPTION_KEY = "schemathesis.captured_exception"


class _CapturedServerException:
    """Container for a server-side exception captured via Flask signal."""

    __slots__ = ("exception",)

    def __init__(self) -> None:
        self.exception: BaseException | None = None


@contextmanager
def _capture_server_exception(application: object) -> Generator[_CapturedServerException, None, None]:
    """Capture the unhandled exception of the Flask request that carries the yielded container."""
    captured = _CapturedServerException()
    try:
        from flask import Flask, got_request_exception, has_request_context, request
        from werkzeug.exceptions import HTTPException
    except ImportError:
        yield captured
        return

    if not isinstance(application, Flask):
        yield captured
        return

    def _on_exception(sender: Flask, exception: BaseException, **_: object) -> None:
        # The signal is shared by all requests to the app, including concurrent and nested ones
        if not has_request_context() or request.environ.get(_CAPTURED_EXCEPTION_KEY) is not captured:
            return
        # Some extensions emit this signal for HTTP errors they already turned into a response
        if isinstance(exception, HTTPException):
            return
        captured.exception = exception

    got_request_exception.connect(_on_exception, application)
    try:
        yield captured
    finally:
        got_request_exception.disconnect(_on_exception, application)


def _cookie_host(data: dict[str, Any]) -> str:
    """Host that cookies must belong to for the test client to send them with the request."""
    from werkzeug.test import EnvironBuilder
    from werkzeug.wsgi import get_current_url

    try:
        environ = EnvironBuilder(base_url=data.get("base_url"), headers=data["headers"]).get_environ()
        host = urlsplit(get_current_url(environ, host_only=True)).hostname or wsgi.HOST
        # The client stores cookies under the encoded host and never matches them to one that encoding changes.
        return host if host.encode("idna").decode() == host else wsgi.HOST
    except ValueError:
        # No cookie belongs to a malformed host.
        return wsgi.HOST


@contextmanager
def cookie_handler(
    client: werkzeug.Client, cookies: dict[str, Any], removed: list[str], host: str
) -> Generator[None, None, None]:
    """Send `cookies` and none of the `removed` ones to `host` once, then bring back the ones the client had."""
    replaced = []
    try:
        for key in {**dict.fromkeys(removed), **cookies}:
            original = client.get_cookie(key, domain=host)
            if key in cookies:
                # A `None` cookie goes with an empty value, as other transports send it.
                value = "" if cookies[key] is None else cookies[key]
                value = _without_quotes(key, value) if isinstance(value, str) else value
                client.set_cookie(key=key, value=value, domain=host)
            else:
                client.delete_cookie(key=key, domain=host)
            replaced.append((key, original, client.get_cookie(key, domain=host)))
        yield
    finally:
        for key, original, sent in replaced:
            # The application set or deleted this cookie in its response.
            if client.get_cookie(key, domain=host) is not sent:
                continue
            if original is None:
                client.delete_cookie(key=key, domain=host)
            else:
                client.set_cookie(
                    key=key,
                    value=original.decoded_value,
                    domain=host,
                    origin_only=original.origin_only,
                    expires=original.expires,
                    max_age=original.max_age,
                    secure=original.secure,
                    httponly=original.http_only,
                    samesite=original.same_site,
                )


def _without_quotes(name: str, value: str) -> str:
    """Text of a cookie value written in quotes, since the test client adds them itself."""
    from werkzeug.sansio.http import parse_cookie

    if value.startswith('"') and value.endswith('"'):
        return parse_cookie(f"{name}={value}").get(name, value)
    return value


WSGI_TRANSPORT = WSGITransport()
# Werkzeug encodes multipart forms itself and takes text as `str`; those serializers are replaced below.
WSGI_TRANSPORT._copy_serializers_from(REQUESTS_TRANSPORT)


def _to_werkzeug_parts(files: list | None, data: dict[str, Any] | None) -> dict[str, list]:
    """Reshape multipart parts into the field mapping Werkzeug encodes into a request body."""
    from werkzeug.datastructures import FileStorage

    parts: dict[str, list] = {}
    for name, value in (data or {}).items():
        parts.setdefault(name, []).extend(value if isinstance(value, list) else [value])
    for name, part in files or []:
        filename, content, *rest = part
        content_type = rest[0] if rest else None
        if filename is None and content_type is None and not isinstance(content, (bytes, Binary)):
            parts.setdefault(name, []).append(content)
        else:
            # Only a file-like part keeps its bytes and filename; receivers read a part with no type as text
            storage = FileStorage(BytesIO(serialize_binary(content)), filename, name, content_type or "text/plain")
            parts.setdefault(name, []).append(storage)
    return parts


def _serialize_non_object_multipart(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    # A raw payload is sent verbatim; other values are encoded into parts
    if value is None or isinstance(value, (str, bytes)):
        return {"data": value}
    raw_data, content_type = encode_non_object_multipart(ctx, value)
    return {"data": raw_data, "content_type": content_type}


@WSGI_TRANSPORT.serializer("multipart/form-data", "multipart/mixed")
def multipart_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    if isinstance(value, dict):
        return _serialize_multipart_parts(ctx, value)
    return _serialize_non_object_multipart(ctx, value)


def _serialize_multipart_parts(ctx: SerializationContext, value: dict[str, Any]) -> dict[str, Any]:
    files, data = prepare_multipart_parts(ctx, value)
    parts = _to_werkzeug_parts(files, data)
    subtype = media_types.parse(ctx.case.media_type or "multipart/form-data")[1]
    if subtype in ("form-data", "*"):
        return {"data": parts}
    from werkzeug.test import stream_encode_multipart

    # Werkzeug builds a body only for `multipart/form-data`, so other subtypes are encoded here
    stream, _, boundary = stream_encode_multipart(parts)
    return {"data": stream.read(), "content_type": f'multipart/{subtype}; boundary="{boundary}"'}


@WSGI_TRANSPORT.serializer("text/plain")
def text_serializer(ctx: SerializationContext, value: Body) -> dict[str, Any]:
    if isinstance(value, bytes):
        return {"data": value}
    return {"data": to_wire_text(value)}
