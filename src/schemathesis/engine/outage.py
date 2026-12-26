"""Detecting a server that stopped responding in the middle of a run."""

from __future__ import annotations

import os
import socket
import textwrap
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from schemathesis.engine import events
from schemathesis.engine.errors import (
    ServerUnavailable,
    build_code_sample,
    is_connection_refused,
    is_unrecoverable_network_error,
    server_address,
)
from schemathesis.engine.health import HealthState

if TYPE_CHECKING:
    import requests

    from schemathesis.core.transport import Response
    from schemathesis.engine.context import TransportKwargs
    from schemathesis.engine.run import PhaseName
    from schemathesis.generation.case import Case

SERVER_LABEL = "Server"
CONFIRMATION_ATTEMPTS = 3
CONFIRMATION_INTERVAL = 0.5
CONFIRMATION_TIMEOUT = 1.0
# Enough to cover every worker's last few requests without pinning their payloads for the whole run.
RECENT_LIMIT = 50
# A crash can lag behind the request that caused it; anything older is only in `--report=har`.
REPORTED_REQUESTS = 5

Address = tuple[str, int]


@dataclass(frozen=True, slots=True)
class _Scheme:
    tls: bool
    default_port: int
    # HAR reports record only HTTP requests.
    recordable: bool
    # gRPC reads its own proxy variables, in lower case only and without `all_proxy`; `None` defers to `requests`.
    proxy_variables: tuple[str, ...] | None = None


_GRPC_PROXY_VARIABLES = ("grpc_proxy", "https_proxy", "http_proxy")
_SCHEMES = {
    "http": _Scheme(tls=False, default_port=80, recordable=True),
    "https": _Scheme(tls=True, default_port=443, recordable=True),
    # gRPC targets without a port use 443, as gRPC clients do for both schemes.
    "grpc": _Scheme(tls=False, default_port=443, recordable=False, proxy_variables=_GRPC_PROXY_VARIABLES),
    "grpcs": _Scheme(tls=True, default_port=443, recordable=False, proxy_variables=_GRPC_PROXY_VARIABLES),
}
_OTHER_SCHEME = _Scheme(tls=False, default_port=80, recordable=False)


def _scheme(url: str) -> _Scheme:
    return _SCHEMES.get(urlsplit(url).scheme, _OTHER_SCHEME)


@dataclass(slots=True)
class SentRequest:
    case: Case
    transport_kwargs: TransportKwargs
    address: Address
    request: requests.PreparedRequest | requests.Request | None = None
    # `None` while in flight, `False` once the request failed without ever reaching the server.
    reached_server: bool | None = None
    # A reset reaches whatever accepted the connection, which may be a proxy; only a response proves the server ran.
    responded: bool = False
    # The connection broke while waiting for the response; a timeout does not count, the server may still be working.
    reset: bool = False
    # Positions of the start and the end on one shared clock, to tell which requests were in flight when another ended.
    started: int = 0
    finished: int = 0
    error: requests.RequestException | None = None

    def as_reproduction_command(self) -> str:
        return build_code_sample(self.case, self.request, self.transport_kwargs)


class ServerMonitor:
    """Tracks recently sent requests, to tell a dead server from a single refused request."""

    __slots__ = (
        "_recent",
        "_lock",
        "_confirmation_lock",
        "_message",
        "_recordable",
        "_culprit_error",
        "_health",
        "_clock",
    )

    def __init__(self, health: HealthState | None = None) -> None:
        self._health = health if health is not None else HealthState()
        # In send order, so the newest entries are the last ones a dying server saw.
        self._recent: deque[SentRequest] = deque(maxlen=RECENT_LIMIT)
        self._lock = threading.Lock()
        self._confirmation_lock = threading.Lock()
        self._message: str | None = None
        self._recordable = True
        self._culprit_error: requests.RequestException | None = None
        self._clock = 0

    def track(self, case: Case, send: Callable[[], Response], *, transport_kwargs: TransportKwargs) -> Response:
        """Send a request, remembering it for as long as it could explain an outage."""
        import requests

        sent = self._start(case, transport_kwargs=transport_kwargs)
        try:
            response = send()
        except requests.RequestException as exc:
            # Breaking after connecting still proves the server was there.
            reached_server = is_unrecoverable_network_error(exc)
            self._finish(sent, exc.request, reached_server=reached_server, error=exc)
            if reached_server:
                self._health.record_transport_failure(operation_label=case.operation.label, now=time.monotonic())
            raise
        self._finish(sent, response.request, reached_server=True, responded=True)
        self._health.record_completion(
            operation_label=case.operation.label, now=time.monotonic(), elapsed=response.elapsed
        )
        return response

    def _start(self, case: Case, *, transport_kwargs: TransportKwargs) -> SentRequest | None:
        """Remember a request before it goes out, so the one that never comes back is remembered too."""
        base_url = case.operation.base_url
        address = _address(base_url) if base_url is not None else None
        if address is None:
            return None
        sent = SentRequest(case=case, transport_kwargs=transport_kwargs, address=address)
        with self._lock:
            self._clock += 1
            sent.started = self._clock
            self._recent.append(sent)
        return sent

    def _finish(
        self,
        sent: SentRequest | None,
        request: requests.PreparedRequest | requests.Request | None,
        *,
        reached_server: bool,
        responded: bool = False,
        error: requests.RequestException | None = None,
    ) -> None:
        if sent is None:
            return
        with self._lock:
            self._clock += 1
            sent.request = request
            sent.reached_server = reached_server
            sent.responded = responded
            sent.reset = error is not None and _is_reset(error)
            sent.error = error
            sent.finished = self._clock

    def is_down(self, exc: Exception) -> bool:
        """Whether a refused or reset connection means the server is gone for the rest of the run."""
        import requests

        if not isinstance(exc, requests.ConnectionError):
            return False
        refused = is_connection_refused(exc)
        if not self._recent or exc.request is None or not (refused or _is_reset(exc)):
            return False
        url = str(exc.request.url)
        # An unparsable address matches nothing, since every tracked request has one.
        address = _address(url)
        with self._lock:
            recent = [item for item in self._recent if item.address == address]
        newest = list(reversed(recent))
        # A proxy may be the one resetting, and a probe cannot reach the server past it.
        if not refused and newest and _is_sent_through_proxy(newest[0], url):
            return False
        responded = [item for item in newest if item.responded]
        # A server that never responded was not running to begin with; that stays a per-operation error. A refusal
        # rules out a proxy in front, so an earlier reset proves the server ran; after a reset only a response does.
        if not (responded or (refused and any(item.reached_server for item in newest))):
            return False
        # Workers refused meanwhile wait here for one verdict instead of probing the server in parallel.
        with self._confirmation_lock:
            if self._message is not None:
                return True
            if refused:
                alive = accepts_connections(newest[0].address)
            else:
                alive = responds_after_reset(newest[0].address, https=_scheme(url).tls)
            if alive:
                return False
            # A crash breaks every request the server was handling, so any reset since its last response may be the
            # cause. The first one marks the crash: of the requests sent before it, the newest is the likeliest
            # cause, since the server survived the older ones for longer. Later resets come from a proxy left behind.
            last_response = max((item.finished for item in responded), default=0)
            resets = [item for item in recent if item.reset and item.finished > last_response]
            crashed_at = min((item.finished for item in resets), default=0)
            cut_off = [item for item in reversed(resets) if item.started < crashed_at]
            after_crash = [item for item in resets if item.started > crashed_at]
            # Without a reset, a request still in flight is the likeliest culprit. List only one, so workers left
            # hanging by the same outage do not crowd out the payload that caused it.
            in_flight = [item for item in newest if item.reached_server is None][:1]
            # A crash that hangs the server times out its cause and every later request, so the oldest timeout since the
            # last response is shown, after requests the server still held when it went away: slow servers time out too.
            timed_out = [
                item
                for item in recent
                if isinstance(item.error, requests.ReadTimeout) and item.finished > last_response
            ][:1]
            # Masked like the reproduction commands listed under it.
            sanitization = newest[0].case.operation.schema.config.output.sanitization
            self._message = _render_outage(
                server_address(url, sanitization), cut_off + in_flight + timed_out + after_crash + responded
            )
            self._recordable = _scheme(url).recordable
            self._culprit_error = next((item.error for item in cut_off + timed_out), None)
        return True

    def is_after_outage(self, exc: Exception) -> bool:
        """Whether this error is a consequence of the outage; only the likeliest culprit's own drop is not."""
        return not (is_unrecoverable_network_error(exc) and exc is self._culprit_error)

    def outage_error(self, phase: PhaseName | None) -> events.NonFatalError | None:
        """The outage error, or nothing while the server is still responding."""
        if self._message is None:
            return None
        return events.NonFatalError(
            error=ServerUnavailable(
                self._message, recordable=self._recordable, culprit_listed=self._culprit_error is not None
            ),
            phase=phase,
            label=SERVER_LABEL,
            related_to_operation=False,
        )


def _render_outage(address: str, candidates: list[SentRequest]) -> str:
    # A case sent again reproduces the same way, so it is listed once.
    listed = list(dict.fromkeys(item.as_reproduction_command() for item in candidates))[:REPORTED_REQUESTS]
    noun = "request" if len(listed) == 1 else "requests"
    commands = "\n\n".join(textwrap.indent(command, "    ") for command in listed)
    return f"{address} stopped responding. Last {noun} before it went away:\n\n{commands}"


def _is_reset(exc: requests.RequestException) -> bool:
    # A port proxy (e.g. `docker run -p`) in front of a dead process resets connections instead of refusing them.
    import requests

    return not isinstance(exc, requests.Timeout) and is_unrecoverable_network_error(exc)


def _is_sent_through_proxy(sent: SentRequest, url: str) -> bool:
    import requests

    proxy_variables = _scheme(url).proxy_variables
    if proxy_variables is not None:
        if not any(os.environ.get(name) for name in proxy_variables):
            return False
        no_proxy = os.environ.get("no_grpc_proxy", os.environ.get("no_proxy"))  # noqa: SIM112
        return not requests.utils.should_bypass_proxies(url, no_proxy=no_proxy)
    return bool(sent.transport_kwargs.get("proxies")) or bool(requests.utils.get_environ_proxies(url))


def accepts_connections(address: Address) -> bool:
    for attempt in range(CONFIRMATION_ATTEMPTS):
        if attempt:
            time.sleep(CONFIRMATION_INTERVAL)
        try:
            socket.create_connection(address, timeout=CONFIRMATION_TIMEOUT).close()
        except OSError:
            continue
        return True
    return False


def responds_after_reset(address: Address, *, https: bool) -> bool:
    """Whether something behind the accepted connection is alive, since a port proxy accepts it either way."""
    for attempt in range(CONFIRMATION_ATTEMPTS):
        if attempt:
            time.sleep(CONFIRMATION_INTERVAL)
        try:
            sock = socket.create_connection(address, timeout=CONFIRMATION_TIMEOUT)
        except OSError:
            continue
        with sock:
            try:
                if https:
                    import ssl

                    context = ssl.create_default_context()
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                    context.wrap_socket(sock, server_hostname=address[0]).close()
                    return True
                sock.sendall(b"HEAD / HTTP/1.0\r\n\r\n")
                if sock.recv(1):
                    return True
            except TimeoutError:
                # Holding the connection open without a word is a busy server; a proxy with nothing behind resets.
                return True
            except OSError:
                pass
    return False


def _address(url: str) -> Address | None:
    parts = urlsplit(url)
    if parts.hostname is None:
        return None
    return parts.hostname, parts.port or _SCHEMES.get(parts.scheme, _OTHER_SCHEME).default_port
