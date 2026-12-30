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
from enum import Enum, auto
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from schemathesis.core.failures import labeled_command
from schemathesis.core.time_budget import BudgetExpired
from schemathesis.core.transport import SERVER_GONE_ATTRIBUTE
from schemathesis.engine import events
from schemathesis.engine.errors import (
    ServerUnavailable,
    build_code_sample,
    is_connection_refused,
    is_dropped_connection,
    is_unrecoverable_network_error,
    server_address,
)
from schemathesis.engine.health import HealthState

if TYPE_CHECKING:
    import requests

    from schemathesis.core.transport import Response
    from schemathesis.engine.context import TransportKwargs
    from schemathesis.engine.control import ExecutionControl
    from schemathesis.engine.run import PhaseName
    from schemathesis.generation.case import Case

SERVER_LABEL = "Server"
CONFIRMATION_ATTEMPTS = 3
CONFIRMATION_INTERVAL = 0.5
CONFIRMATION_TIMEOUT = 1.0
# Seconds a crashed server gets to start again before the run gives up on it.
RESTART_TIMEOUT = 10.0
# Enough to cover every worker's last few requests without pinning their payloads for the whole run.
RECENT_LIMIT = 50
# A crash can lag behind the request that caused it; anything older is only in `--report=har`.
REPORTED_REQUESTS = 5
SUSPECT_LABEL = "The server responded to this request; this or the next one may have crashed it"
LAST_SERVED_LABEL = "The server went away after it responded to this request, which may have crashed it"
REFUSED_LABEL = "The server was already down when this request was sent"

Address = tuple[str, int]


class ServerStatus(Enum):
    """What a failed request says about the server."""

    RESPONDING = auto()
    # A request crashed it, and it responds again.
    RESTARTED = auto()
    DOWN = auto()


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
    # Without the body, which would be kept in memory for nothing.
    response: Response | None = None
    # The connection broke while waiting for the response; a timeout does not count, the server may still be working.
    reset: bool = False
    # Positions of the start and the end on one shared clock, to tell which requests were in flight when another ended.
    started: int = 0
    finished: int = 0
    error: requests.RequestException | None = None
    # The server still responded after this request failed.
    survived: bool = False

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
        "_control",
        "_clock",
        "_restarted_at",
    )

    def __init__(self, health: HealthState | None = None, control: ExecutionControl | None = None) -> None:
        self._health = health if health is not None else HealthState()
        # Tells when the run stops, so that waiting for a restart does not outlast it.
        self._control = control
        # In send order, so the newest entries are the last ones a dying server saw.
        self._recent: deque[SentRequest] = deque(maxlen=RECENT_LIMIT)
        self._lock = threading.Lock()
        self._confirmation_lock = threading.Lock()
        self._message: str | None = None
        self._recordable = True
        self._culprit_error: requests.RequestException | None = None
        self._clock = 0
        # Position of the last restart; failures of requests sent before it are settled.
        self._restarted_at = 0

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
            elif isinstance(exc, requests.ConnectionError) and is_connection_refused(exc):
                setattr(exc, SERVER_GONE_ATTRIBUTE, self._find_last_responded(exc) is not None)
            raise
        except BudgetExpired:
            # Cut off by the time limit, the request says nothing about the server.
            self._forget(sent)
            raise
        self._finish(sent, response.request, reached_server=True, response=response.truncated(0))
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

    def _forget(self, sent: SentRequest | None) -> None:
        with self._lock:
            self._recent = deque((item for item in self._recent if item is not sent), maxlen=RECENT_LIMIT)

    def _finish(
        self,
        sent: SentRequest | None,
        request: requests.PreparedRequest | requests.Request | None,
        *,
        reached_server: bool,
        response: Response | None = None,
        error: requests.RequestException | None = None,
    ) -> None:
        if sent is None:
            return
        with self._lock:
            self._clock += 1
            sent.request = request
            sent.reached_server = reached_server
            sent.responded = response is not None
            sent.response = response
            sent.reset = error is not None and is_dropped_connection(error)
            sent.error = error
            sent.finished = self._clock

    def check_status(self, exc: Exception) -> ServerStatus:
        """Tell whether a refused or reset connection means the server went down, giving it time to restart."""
        import requests

        if not isinstance(exc, requests.ConnectionError):
            return ServerStatus.RESPONDING
        refused = is_connection_refused(exc)
        if not self._recent or exc.request is None or not (refused or is_dropped_connection(exc)):
            return ServerStatus.RESPONDING
        url = str(exc.request.url)
        # An unparsable address matches nothing, since every tracked request has one.
        address = _address(url)
        with self._lock:
            recent = [item for item in self._recent if item.address == address]
            sent = next((item for item in recent if item.error is exc), None)
            # Requests that checks send themselves are not remembered.
            started = sent.started if sent is not None else self._clock
        newest = list(reversed(recent))
        # A proxy may be the one resetting, and a probe cannot reach the server past it.
        if not refused and newest and _is_sent_through_proxy(newest[0], url):
            return ServerStatus.RESPONDING
        responded = [item for item in newest if item.responded]
        # A server that never responded was not running to begin with; that stays a per-operation error. A refusal
        # rules out a proxy in front, so an earlier reset proves the server ran; after a reset only a response does.
        if not (responded or (refused and any(item.reached_server for item in newest))):
            return ServerStatus.RESPONDING

        def is_alive() -> bool:
            return is_responding(newest[0].address, https=_scheme(url).tls)

        def settle_restart() -> bool:
            """Record the request that crashed the server, if there is one."""
            cut_off, _ = self._split_by_crash(recent)
            # A dropped request of a check is not remembered, but it is the only one that could crash the server.
            culprit = cut_off[0].error if cut_off else None if refused else exc
            if culprit is None:
                return False
            self._culprit_error = culprit
            with self._lock:
                self._clock += 1
                self._restarted_at = self._clock
            return True

        # Workers refused meanwhile wait here for one verdict instead of probing the server in parallel.
        with self._confirmation_lock:
            if self._message is not None:
                return ServerStatus.DOWN
            if started < self._restarted_at:
                return ServerStatus.RESTARTED
            if sent is not None and sent.survived:
                return ServerStatus.RESPONDING
            for attempt in range(CONFIRMATION_ATTEMPTS):
                if attempt:
                    time.sleep(CONFIRMATION_INTERVAL)
                if not is_alive():
                    continue
                if attempt and settle_restart():
                    return ServerStatus.RESTARTED
                if sent is not None:
                    sent.survived = True
                return ServerStatus.RESPONDING
            cut_off, after_crash = self._split_by_crash(recent)
            last_response = max((item.finished for item in responded), default=0)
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
            # Kept from before the wait, as requests still in flight fail during it and drop out of the candidates.
            message = _render_outage(
                server_address(url, sanitization), cut_off + in_flight + timed_out + after_crash + responded
            )
            culprit_error = next((item.error for item in cut_off + timed_out), None)
            # A server that crashed after responding would go on crashing, as nothing tells which operation to stop.
            may_know_culprit = bool(cut_off or in_flight) or not refused
            if may_know_culprit and self._wait_for_restart(is_alive) and settle_restart():
                return ServerStatus.RESTARTED
            self._message = message
            self._recordable = _scheme(url).recordable
            self._culprit_error = culprit_error
        return ServerStatus.DOWN

    def _split_by_crash(self, recent: list[SentRequest]) -> tuple[list[SentRequest], list[SentRequest]]:
        """Requests cut off by the crash, the likeliest cause first, and those dropped after it.

        A crash breaks every request the server was handling. The first one to fail marks the crash: of the requests
        sent before it, the newest is the likeliest cause, since the server survived the older ones for longer.
        Later resets come from a proxy left behind.
        """
        resets = [item for item in recent if item.reset and not item.survived and item.started > self._restarted_at]
        crashed_at = min((item.finished for item in resets), default=0)
        cut_off = [item for item in reversed(resets) if item.started < crashed_at]
        return cut_off, [item for item in resets if item.started > crashed_at]

    def _wait_for_restart(self, is_alive: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + RESTART_TIMEOUT
        while time.monotonic() < deadline:
            if self._control is not None and self._control.is_stopped:
                return False
            time.sleep(CONFIRMATION_INTERVAL)
            if is_alive():
                return True
        return False

    def find_suspect(self, exc: Exception) -> SentRequest | None:
        """The last request that got a response, if the server was gone when the failed one was sent.

        A crash can lag behind the response, so the request that finds the connection closed may not be its cause.
        """
        return self._find_last_responded(exc) if getattr(exc, SERVER_GONE_ATTRIBUTE, False) else None

    def _find_last_responded(self, exc: Exception) -> SentRequest | None:
        """The request whose response arrived last before the one that failed with `exc` ended."""
        with self._lock:
            recent = list(self._recent)
        failed = next((item for item in recent if item.error is exc), None)
        responded = [
            item
            for item in recent
            # Requests that checks send themselves are not remembered.
            if failed is not None
            and item.responded
            and item.address == failed.address
            and item.finished < failed.finished
        ]
        return max(responded, key=lambda item: item.finished, default=None)

    def is_after_outage(self, exc: Exception) -> bool:
        """Whether this error is a consequence of the last outage; only the likeliest culprit's own drop is not."""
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


def build_crash_sample(
    case: Case, exc: requests.RequestException, transport_kwargs: TransportKwargs, *, suspect: SentRequest | None
) -> str:
    """Commands that repeat a request the server did not respond to, after the one that may have crashed the server."""
    import requests

    command = build_code_sample(case, exc.request, transport_kwargs)
    if suspect is None:
        return command
    label, refused_label = SUSPECT_LABEL, None
    retries = case.operation.schema.config.request_retries_for(operation=case.operation)
    # A refused request never reached the server, unless an earlier attempt to send it did.
    if not retries and isinstance(exc, requests.ConnectionError) and is_connection_refused(exc):
        label, refused_label = LAST_SERVED_LABEL, REFUSED_LABEL
    return "\n".join(
        (labeled_command(suspect.as_reproduction_command(), label), labeled_command(command, refused_label))
    )


def _render_outage(address: str, candidates: list[SentRequest]) -> str:
    # A case sent again reproduces the same way, so it is listed once.
    listed = list(dict.fromkeys(item.as_reproduction_command() for item in candidates))[:REPORTED_REQUESTS]
    noun = "request" if len(listed) == 1 else "requests"
    commands = "\n\n".join(textwrap.indent(command, "    ") for command in listed)
    return f"{address} stopped responding. Last {noun} before it went away:\n\n{commands}"


def _is_sent_through_proxy(sent: SentRequest, url: str) -> bool:
    import requests

    proxy_variables = _scheme(url).proxy_variables
    if proxy_variables is not None:
        if not any(os.environ.get(name) for name in proxy_variables):
            return False
        no_proxy = os.environ.get("no_grpc_proxy", os.environ.get("no_proxy"))  # noqa: SIM112
        return not requests.utils.should_bypass_proxies(url, no_proxy=no_proxy)
    return bool(sent.transport_kwargs.get("proxies")) or bool(requests.utils.get_environ_proxies(url))


def is_responding(address: Address, *, https: bool) -> bool:
    """Whether something behind the accepted connection is alive, since a port proxy accepts it either way."""
    try:
        sock = socket.create_connection(address, timeout=CONFIRMATION_TIMEOUT)
    except OSError:
        return False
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
            return bool(sock.recv(1))
        except TimeoutError:
            # Holding the connection open without a word is a busy server; a proxy with nothing behind resets.
            return True
        except OSError:
            return False


def _address(url: str) -> Address | None:
    parts = urlsplit(url)
    if parts.hostname is None:
        return None
    return parts.hostname, parts.port or _SCHEMES.get(parts.scheme, _OTHER_SCHEME).default_port
