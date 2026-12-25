from __future__ import annotations

import atexit
import http
import io
import math
import threading
import types
from collections.abc import Awaitable, Callable
from contextlib import ExitStack, suppress
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote, urljoin, urlsplit

import anyio
import requests
import requests.adapters
import urllib3
from anyio.from_thread import start_blocking_portal
from anyio.streams.stapled import StapledObjectStream
from urllib3.exceptions import ReadTimeoutError

from schemathesis.core import media_types
from schemathesis.core.errors import UnexpectedExit
from schemathesis.core.transport import (
    APP_EXCEPTION_ATTRIBUTE,
    DEFAULT_MAX_STREAM_EVENTS,
    STREAM_CUT_SHORT_ATTRIBUTE,
    EventStreamBuffer,
    find_header,
)

if TYPE_CHECKING:
    from concurrent.futures import Future

    from anyio.from_thread import BlockingPortal
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

Message = dict[str, Any]
Scope = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

# `Host` header the test client sends, unless the request overrides it.
HOST = "testserver"

_LOCK = threading.Lock()
_STACK = ExitStack()
_PORTAL: BlockingPortal | None = None
# Keyed by `id(app)` for unhashable or weakref-rejecting apps; a started lifespan keeps the app, and its id, alive.
_LIFESPANS: dict[int, _Lifespan] = {}
_STARTUP_LOCKS: dict[int, threading.Lock] = {}


def _get_portal() -> BlockingPortal:
    # A single event loop thread is shared by every application, so requests do not pay for starting one.
    global _PORTAL

    portal = _PORTAL
    if portal is not None:
        return portal
    with _LOCK:
        if _PORTAL is None:
            _PORTAL = _STACK.enter_context(start_blocking_portal())
            atexit.register(_shutdown)
        return _PORTAL


def shutdown_lifespans() -> None:
    with _LOCK:
        # Dropped from the registry first, so a failing shutdown cannot be retried or repeated.
        lifespans = [lifespan for lifespan in _LIFESPANS.values() if lifespan.error is None]
        _LIFESPANS.clear()

    errors = []
    for lifespan in lifespans:
        try:
            lifespan.stop()
        except Exception as exc:
            errors.append(exc)
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise BaseExceptionGroup("ASGI lifespan shutdown failed", errors)


def _shutdown() -> None:
    global _PORTAL

    try:
        shutdown_lifespans()
    except Exception:
        # Nothing can act on a shutdown failure at exit; raising would replace the exit status with a stray traceback.
        pass
    finally:
        with _LOCK:
            assert _PORTAL is not None
            # A worker abandoned by Ctrl-C may have started an application again; waiting for it would never end.
            with suppress(RuntimeError):
                _PORTAL.call(_PORTAL.stop, True)
            _STACK.close()
            _PORTAL = None


async def _call_app(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
    try:
        await app(scope, receive, send)
    except SystemExit as exc:
        # Left alone, it stops the event loop shared by every application.
        raise UnexpectedExit(exc) from exc


class _Lifespan:
    __slots__ = (
        "app",
        "portal",
        "receive_stream",
        "send_stream",
        "task",
        "error",
        "error_traceback",
        "startup_finished",
        "state",
        "asked_for_message",
        "startup_completed",
        "cancel_scope",
    )

    def __init__(self, app: ASGIApp, portal: BlockingPortal) -> None:
        self.app = app
        self.portal = portal
        # `receive_stream` sends messages to the application, `send_stream` sends its replies back.
        self.receive_stream: StapledObjectStream = StapledObjectStream(*anyio.create_memory_object_stream(math.inf))
        self.send_stream: StapledObjectStream = StapledObjectStream(*anyio.create_memory_object_stream(math.inf))
        self.task: Future[None] | None = None
        self.error: BaseException | None = None
        # Every caller raises the same `error`; without resetting to this, each adds its frames to those of the others.
        self.error_traceback: types.TracebackType | None = None
        # Set once startup succeeded or failed; callers arriving during startup wait for it.
        self.startup_finished = threading.Event()
        # Filled in by the application during startup; each request gets a shallow copy.
        self.state: dict[str, Any] = {}
        # Set when the application asks for its first lifespan message.
        self.asked_for_message = False
        # Set when the application reports that it is ready.
        self.startup_completed = False
        # Set when the application starts running.
        self.cancel_scope: anyio.CancelScope

    def start(self) -> None:
        self.task = self.portal.start_task_soon(self._run)
        self.portal.call(self._wait_startup)

    def stop(self) -> None:
        try:
            # An application that stopped handling lifespan messages will never reply to a shutdown.
            if self.task is None or not self.task.done():
                self.portal.call(self._wait_shutdown)
            if self.task is not None:
                # Re-raises a failure the application hit after startup or after reporting shutdown
                self.task.result()
        finally:
            for stream in (self.receive_stream, self.send_stream):
                # Both halves are memory object streams, which close synchronously.
                cast("MemoryObjectSendStream[Any]", stream.send_stream).close()
                cast("MemoryObjectReceiveStream[Any]", stream.receive_stream).close()

    def cancel(self) -> None:
        # Runs in the event loop after the application's first step, even if its task was never stored.
        self.portal.start_task_soon(lambda: self.cancel_scope.cancel())

    async def _app_receive(self) -> Message:
        self.asked_for_message = True
        return await self.receive_stream.receive()

    async def _run(self) -> None:
        scope: Scope = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": self.state}
        try:
            with anyio.CancelScope() as self.cancel_scope:
                await _call_app(self.app, scope, self._app_receive, self.send_stream.send)
        except Exception:
            # Apps without lifespan support reject the scope before asking for a message, and servers keep serving them.
            if self.asked_for_message:
                raise
        finally:
            await self.send_stream.send(None)

    async def _receive(self) -> Message | None:
        # `None` means the application stopped handling lifespan messages; it may have failed doing so.
        message = await self.send_stream.receive()
        if message is None:
            assert self.task is not None
            # Re-raises whatever the application failed with
            self.task.result()
        return message

    async def _wait_startup(self) -> None:
        await self.receive_stream.send({"type": "lifespan.startup"})
        message = await self._receive()
        if message is None:
            return
        assert message["type"] in ("lifespan.startup.complete", "lifespan.startup.failed")
        if message["type"] == "lifespan.startup.failed":
            await self._receive()
            raise RuntimeError(message.get("message") or "ASGI application failed to start")
        self.startup_completed = True

    async def _wait_shutdown(self) -> None:
        await self.receive_stream.send({"type": "lifespan.shutdown"})
        message = await self._receive()
        if message is None:
            return
        assert message["type"] in ("lifespan.shutdown.complete", "lifespan.shutdown.failed")
        await self._receive()


def _lifespan_state(app: ASGIApp) -> dict[str, Any]:
    lifespan = _LIFESPANS.get(id(app))
    return dict(lifespan.state) if lifespan is not None else {}


def _is_startup_error(error: Exception) -> bool:
    """Whether an application raised `error` while starting, before it could handle any request."""
    # Copied, as other threads may start applications meanwhile
    return any(lifespan.error is error for lifespan in list(_LIFESPANS.values()))


def _start_lifespan(app: ASGIApp) -> None:
    key = id(app)

    started = _LIFESPANS.get(key)
    if started is None:
        portal = _get_portal()
        with _LOCK:
            started = _LIFESPANS.get(key)
            # Startup runs outside `_LOCK` so a slow application does not block requests to other ones.
            startup_lock = _STARTUP_LOCKS.setdefault(key, threading.Lock())
    if started is not None:
        started.startup_finished.wait()
        if started.error is not None:
            raise started.error.with_traceback(started.error_traceback)
        return

    with startup_lock:
        started = _LIFESPANS.get(key)
        if started is not None:
            if started.error is not None:
                raise started.error.with_traceback(started.error_traceback)
            return
        lifespan = _Lifespan(app, portal)
        # Registered first: callers share a startup failure instead of retrying it, and exit stops a half-started app.
        _LIFESPANS[key] = lifespan
        try:
            lifespan.start()
        except Exception as exc:
            lifespan.error = exc
            lifespan.error_traceback = exc.__traceback__
            raise
        except BaseException as exc:
            # Only the caller was interrupted, e.g. by Ctrl-C. A ready application stays registered and is shut down as
            # usual; any other is cancelled, as it would block the exit, and the next caller starts it again.
            if not lifespan.startup_completed:
                lifespan.error = exc
                _LIFESPANS.pop(key, None)
                lifespan.cancel()
            raise
        finally:
            lifespan.startup_finished.set()


def _reason_phrase(status_code: int) -> str:
    try:
        return http.HTTPStatus(status_code).phrase
    except ValueError:
        return ""


class _Headers:
    __slots__ = ("headers",)

    def __init__(self, headers: list[tuple[str, str]]) -> None:
        self.headers = headers

    def get_all(self, name: str, default: list[str] | None = None) -> list[str] | None:
        matches = [value for key, value in self.headers if key.lower() == name.lower()]
        return matches or default


class _OriginalResponse:
    # `requests` extracts cookies through the underlying `urllib3` response, and `urllib3` closes it
    # whenever reading the body fails.
    __slots__ = ("msg", "closed")

    def __init__(self, headers: list[tuple[str, str]]) -> None:
        self.msg = _Headers(headers)
        self.closed = False

    def isclosed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


class _ASGIAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, app: ASGIApp, max_stream_events: int, raise_app_exceptions: bool) -> None:
        super().__init__()
        self.app = app
        self.max_stream_events = max_stream_events
        self.raise_app_exceptions = raise_app_exceptions
        self.entered = False

    def close(self) -> None:
        pass

    def send(
        self, request: requests.PreparedRequest, *args: Any, timeout: Any = None, **kwargs: Any
    ) -> requests.Response:
        if self.entered and id(self.app) not in _LIFESPANS:
            # The lifespan was ended by something outside this `with` block; the block still owns one.
            _start_lifespan(self.app)

        parts = urlsplit(str(request.url))
        scheme, path, query = parts.scheme, parts.path, parts.query
        default_port = {"http": 80, "https": 443}[scheme]
        host = parts.hostname or ""
        port = parts.port or default_port
        # IPv6 literals keep their brackets in a `Host` header but not in the ASGI scope.
        header_host = f"[{host}]" if ":" in host else host

        if "host" in request.headers:
            headers: list[tuple[bytes, bytes]] = []
        elif port == default_port:
            headers = [(b"host", header_host.encode())]
        else:
            headers = [(b"host", f"{header_host}:{port}".encode())]
        # Headers travel over the wire as latin-1, so the app gets the same octets a real server would give it.
        headers += [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in request.headers.items()]

        scope: Scope = {
            "type": "http",
            "http_version": "1.1",
            "method": request.method,
            "path": unquote(path),
            "raw_path": path.encode(),
            "root_path": "",
            "scheme": scheme,
            "query_string": query.encode(),
            "headers": headers,
            "client": ["testclient", 50000],
            "server": [host, port],
            "state": _lifespan_state(self.app),
        }

        request_complete = False
        response_started = False
        response_complete: anyio.Event
        # Set for event streams, which may never end
        event_stream: EventStreamBuffer | None = None
        app_scope: anyio.CancelScope
        # `request_method` lets `urllib3` skip content-length enforcement for the empty HEAD body.
        raw_kwargs: dict[str, Any] = {"body": io.BytesIO(), "request_method": request.method}

        async def receive() -> Message:
            nonlocal request_complete

            if request_complete:
                if not response_complete.is_set():
                    await response_complete.wait()
                return {"type": "http.disconnect"}

            body: Any = request.body
            if isinstance(body, str):
                body_bytes: bytes = body.encode("utf-8")
            elif body is None:
                body_bytes = b""
            elif isinstance(body, types.GeneratorType):
                try:
                    chunk = body.send(None)
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    return {"type": "http.request", "body": chunk, "more_body": True}
                except StopIteration:
                    request_complete = True
                    return {"type": "http.request", "body": b""}
            else:
                body_bytes = body

            request_complete = True
            return {"type": "http.request", "body": body_bytes}

        async def send(message: Message) -> None:
            nonlocal response_started, event_stream

            if message["type"] == "http.response.start":
                assert not response_started, 'Received multiple "http.response.start" messages.'
                raw_kwargs["version"] = 11
                raw_kwargs["status"] = message["status"]
                raw_kwargs["reason"] = _reason_phrase(message["status"])
                # Headers travel over the wire as latin-1, so the caller reads the same text a real server returns.
                raw_kwargs["headers"] = [
                    (key.decode("latin-1"), value.decode("latin-1")) for key, value in message.get("headers", [])
                ]
                raw_kwargs["preload_content"] = False
                raw_kwargs["original_response"] = _OriginalResponse(raw_kwargs["headers"])
                content_type = find_header(raw_kwargs["headers"], "Content-Type")
                if media_types.is_sse(content_type):
                    event_stream = EventStreamBuffer(self.max_stream_events)
                response_started = True
            elif message["type"] == "http.response.body":
                # The stream was cut at its event limit; the app has not noticed the cancellation yet
                if app_scope.cancel_called:
                    return
                assert response_started, 'Received "http.response.body" without "http.response.start".'
                assert not response_complete.is_set(), 'Received "http.response.body" after response completed.'
                body = message.get("body", b"") if request.method != "HEAD" else b""
                raw_kwargs["body"].write(body)
                if not message.get("more_body", False):
                    raw_kwargs["body"].seek(0)
                    response_complete.set()
                elif event_stream is not None and event_stream.feed(body):
                    raw_kwargs["body"] = io.BytesIO(event_stream.complete_events)
                    response_complete.set()
                    app_scope.cancel()

        # `requests` uses a (connect, read) pair; only the read half means anything without a socket.
        read_timeout = timeout[1] if isinstance(timeout, tuple) else timeout

        async def run() -> None:
            nonlocal app_scope
            with anyio.CancelScope() as app_scope, anyio.fail_after(read_timeout):
                await _call_app(self.app, scope, receive, send)

        portal = _get_portal()
        response_complete = portal.call(anyio.Event)
        cut_at_deadline = False
        app_exception: Exception | SystemExit | None = None
        try:
            portal.call(run)
        except TimeoutError:
            # An event stream may never end; keep what it sent before the deadline.
            if event_stream is None:
                error = ReadTimeoutError(
                    f"{scheme}://{host}:{port}",  # type: ignore[arg-type]
                    request.url,
                    f"Read timed out. (read timeout={read_timeout})",
                )
                raise requests.exceptions.ReadTimeout(error, request=request) from None
            raw_kwargs["body"] = io.BytesIO(event_stream.complete_events)
            cut_at_deadline = True
        except Exception as exc:
            if self.raise_app_exceptions:
                raise
            app_exception = exc.original_error if isinstance(exc, UnexpectedExit) else exc
            if not response_started:
                # A server would respond with an error; the application left that to its caller
                raw_kwargs.update(
                    version=11,
                    status=500,
                    reason=_reason_phrase(500),
                    headers=[],
                    preload_content=False,
                    original_response=_OriginalResponse([]),
                )
                response_started = True
            raw_kwargs["body"].seek(0)

        assert response_started, "The application did not return a response."

        raw = urllib3.HTTPResponse(**raw_kwargs)
        response = self.build_response(request, raw)
        if cut_at_deadline:
            setattr(response, STREAM_CUT_SHORT_ATTRIBUTE, True)
        if app_exception is not None:
            setattr(response, APP_EXCEPTION_ATTRIBUTE, app_exception)
        return response


class ASGIClient(requests.Session):
    def __init__(
        self,
        app: ASGIApp,
        base_url: str = f"http://{HOST}",
        *,
        max_stream_events: int = DEFAULT_MAX_STREAM_EVENTS,
        raise_app_exceptions: bool = True,
    ) -> None:
        super().__init__()
        self.adapter = _ASGIAdapter(app, max_stream_events, raise_app_exceptions)
        self.mount("http://", self.adapter)
        self.mount("https://", self.adapter)
        self.headers.update({"user-agent": "testclient"})
        self.app = app
        self.base_url = base_url

    def request(self, method: str | bytes, url: str | bytes, *args: Any, **kwargs: Any) -> requests.Response:
        if isinstance(url, bytes):
            url = url.decode("utf-8")
        return super().request(method, urljoin(self.base_url, url), *args, **kwargs)

    def __enter__(self) -> ASGIClient:
        _start_lifespan(self.app)
        self.adapter.entered = True
        return self

    def __exit__(self, *args: Any) -> None:
        self.adapter.entered = False
        super().__exit__(*args)


def get_client(
    app: ASGIApp, *, max_stream_events: int = DEFAULT_MAX_STREAM_EVENTS, raise_app_exceptions: bool = True
) -> ASGIClient:
    return ASGIClient(app, max_stream_events=max_stream_events, raise_app_exceptions=raise_app_exceptions)
