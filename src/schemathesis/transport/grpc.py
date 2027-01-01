from __future__ import annotations

import base64
import json
import socket
import ssl
import threading
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import grpc
import requests
from google.protobuf import json_format, message, message_factory

# googleapis-common-protos ships no type information.
from google.rpc import status_pb2  # type: ignore[import-untyped]
from typing_extensions import override

from schemathesis.core import Body
from schemathesis.core.errors import IncorrectUsage, read_timeout_error
from schemathesis.core.rate_limit import ratelimit
from schemathesis.core.text import base64_text
from schemathesis.core.timing import Instant
from schemathesis.core.transport import Response
from schemathesis.specs.grpc.converter import message_to_json
from schemathesis.specs.grpc.schemas import MEDIA_TYPE, parse_target, prepare_call_kwargs, request_metadata
from schemathesis.transport import BaseTransport, SerializationContext, retry_on_transport_errors
from schemathesis.transport.prepare import drops_auth

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from google.protobuf.descriptor import Descriptor

    from schemathesis.generation.case import Case

# How long the check for a server that speaks TLS waits to connect and finish the handshake.
TLS_CHECK_TIMEOUT = 0.5
# Coarse platform timers can fire a deadline this long before it is due on the client's clock.
DEADLINE_CLOCK_TOLERANCE = 0.05
CHANNEL_OPTIONS = (
    # Servers attach error details as metadata; the default 8 KB limit turns large ones into a client-side failure.
    ("grpc.max_metadata_size", 1024 * 1024),
    # Responses of any size get validated, instead of failing on the client past the default 4 MB limit.
    ("grpc.max_receive_message_length", -1),
    # The server keeps no headers for reuse, so one unparsable response header cannot fail later responses.
    ("grpc.http2.hpack_table_size.decoder", 0),
)
# Channels with equal options share connections; the reachability probe needs its own.
PROBE_CHANNEL_OPTIONS = (*CHANNEL_OPTIONS, ("grpc.use_local_subchannel_pool", 1))

ChannelKey = tuple[str, bool, "bool | str", "str | tuple[str, str] | None"]
# How the gRPC runtime reports a failed TLS handshake or certificate check.
TLS_FAILURE_MARKERS = (
    "Tls handshake failed",
    "Ssl handshake failed",
    "verification check failed",
    "is not in peer certificate",
)
TLS_FAILED = "TLS handshake with {address} failed: {details}"
TLS_EXPECTED = "The server expects TLS; use `grpcs://{address}`"
MTLS_EXPECTED = "The server may require a client certificate; use `--request-cert` and `--request-cert-key`"
GRPC_EXPECTED = "The server does not support HTTP/2; use a gRPC endpoint"
# Ways gRPC names a connection the server closed, depending on the platform.
CLOSED_CONNECTION_DETAILS = ("socket closed", "end of tcp stream", "connection reset", "connection aborted")
NO_RESPONSE_MESSAGE = "cardinality violation: received no response message from non-server-streaming RPC"
# How gRPC fails a call it did not send because the channel has no connection.
NOT_CONNECTED = "failed to connect to all addresses"


class GrpcTransport(BaseTransport["requests.Session"]):
    """Sends a case as a unary call; one instance per schema, so channels live as long as it."""

    def __init__(self) -> None:
        super().__init__()
        self._channels: dict[ChannelKey, grpc.Channel] = {}
        # Channels the server responded on; a call dropped on any other one cannot be shown to have reached it.
        self._responded: set[grpc.Channel] = set()
        self._lock = threading.Lock()
        # Coverage cases go out only in media types the transport can encode.
        self.serializer(MEDIA_TYPE)(serialize_message)

    @override
    def send(
        self,
        case: Case,
        *,
        session: requests.Session | None = None,
        base_url: str | None = None,
        headers: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        verify: bool | str | None = None,
        cert: str | tuple[str, str] | None = None,
        proxies: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> Response:
        config = case.operation.schema.config
        # Direct calls pass nothing, so the config fills in what the caller left out.
        settings = config.request_settings_for(operation=case.operation)
        if verify is None:
            verify = True if settings.verify is None else settings.verify
        cert = cert or settings.cert
        if timeout is None:
            timeout = settings.network_timeout
        base_url = base_url or case.operation.base_url
        if session is not None and session.headers:
            # Headers from config and CLI options override the case's own, so they replace values a crash file masked.
            headers = {**session.headers, **(headers or {})}
        request_headers = request_metadata(case, headers)
        auth = case._auth or (session.auth if session is not None and not drops_auth(kwargs) else None)
        if auth is not None and not isinstance(auth, tuple):
            raise IncorrectUsage(
                "`requests` auth objects are not supported for gRPC targets; "
                "pass credentials as headers, basic auth or an `@schemathesis.auth()` class"
            )
        address, tls = prepare_target(
            base_url, verify, request_headers, uses_proxy=bool(proxies or settings.proxy), auth=auth
        )
        call_kwargs = prepare_call_kwargs(case, request_headers)
        method = case.operation.definition.raw
        request = requests.Request(
            method="POST",
            url=case.operation.schema.build_request_url(case, base_url),
            headers=request_headers,
            data=call_kwargs["request"],
        ).prepare()
        channel = self._channel(address, tls, verify, cert)
        # No serializers: the call sends and receives bytes, or no message at all.
        call: grpc.UnaryUnaryMultiCallable[bytes, bytes | None] = channel.unary_unary(case.path)
        retries = config.request_retries_for(operation=case.operation) or 0
        attempt = partial(
            self._call,
            call,
            call_kwargs,
            request,
            channel=channel,
            address=address,
            tls=tls,
            verify=verify,
            cert=cert,
            base_url=base_url,
        )
        with ratelimit(
            config.rate_limit_for(operation=case.operation), config.base_url, case.operation.schema.time_budget
        ):
            content, outcome, elapsed = retry_on_transport_errors(
                attempt, retries=retries, timeout=timeout, time_budget=case.operation.schema.time_budget
            )
        self._responded.add(channel)
        return _to_response(
            outcome,
            content,
            output_type=method.output_type,
            request=request,
            elapsed=elapsed,
            verify=verify is not False,
        )

    def _channel(self, address: str, tls: bool, verify: bool | str, cert: str | tuple[str, str] | None) -> grpc.Channel:
        key: ChannelKey = (address, tls, verify, cert)
        with self._lock:
            channel = self._channels.get(key)
            if channel is None:
                channel = create_channel(address, tls, verify, cert)
                self._channels[key] = channel
            return channel

    def _call(
        self,
        call: grpc.UnaryUnaryMultiCallable[bytes, bytes | None],
        call_kwargs: dict[str, Any],
        request: requests.PreparedRequest,
        timeout: float,
        *,
        channel: grpc.Channel,
        address: str,
        tls: bool,
        verify: bool | str,
        cert: str | tuple[str, str] | None,
        base_url: str,
    ) -> tuple[bytes | None, grpc.Call, float]:
        """Content, outcome and response time of one call; network-level failures raise `requests` errors."""
        # Whether the server refused a new connection, once a call fails before being sent.
        unreachable = False
        try:
            try:
                started_at = Instant()
                content, outcome = call.with_call(**call_kwargs, timeout=timeout)
            except grpc.RpcError as error:
                if not (cast(grpc.Call, error).details() or "").startswith(NOT_CONNECTED):
                    raise
                unreachable = not _is_reachable(address, tls, verify, cert, timeout)
                if unreachable:
                    raise
                # The server is up; a channel that failed to connect fails calls unsent until it retries
                started_at = Instant()
                content, outcome = call.with_call(**call_kwargs, timeout=timeout, wait_for_ready=True)
        except grpc.RpcError as error:
            # Taken before the reachability check, which is not part of the response time.
            elapsed = started_at.elapsed
            # Every error a unary call raises is also the call itself.
            outcome = cast(grpc.Call, error)
            code = outcome.code()
            # Errors are wrapped the way `requests` wraps its own, so error reports read the inner one.
            # Servers send DEADLINE_EXCEEDED with any text too; only one arriving at the timeout is a read timeout.
            if code == grpc.StatusCode.DEADLINE_EXCEEDED and started_at.elapsed >= timeout - DEADLINE_CLOCK_TOLERANCE:
                raise read_timeout_error(base_url, timeout, request) from error
            if code == grpc.StatusCode.UNAVAILABLE and (
                unreachable or not _is_reachable(address, tls, verify, cert, timeout)
            ):
                cause = _unavailable_error(
                    outcome.details() or "",
                    address=address,
                    tls=tls,
                    base_url=base_url,
                    responded=channel in self._responded,
                )
                raise requests.exceptions.ConnectionError(cause, request=request) from cause
            return b"", outcome, elapsed
        return content, outcome, started_at.elapsed


def _to_response(
    outcome: grpc.Call,
    content: bytes | None,
    *,
    output_type: Descriptor,
    request: requests.PreparedRequest,
    elapsed: float,
    verify: bool,
) -> Response:
    code = outcome.code()
    details = outcome.details() or ""
    if content is None:
        # A unary call responds with exactly one message, so clients turn an OK without one into an error.
        code = grpc.StatusCode.INTERNAL
        details = NO_RESPONSE_MESSAGE
        content = b""
    headers = _response_metadata(outcome, code, details)
    return Response(
        status_code=code.value[0],
        headers=headers,
        content=content,
        request=request,
        elapsed=elapsed,
        verify=verify,
        message=code.name,
        http_version="2",
        render_content=_content_renderer(code, output_type, headers),
        status_line=f"{code.name}: {details}" if details else code.name,
    )


def _response_metadata(outcome: grpc.Call, code: grpc.StatusCode, details: str) -> dict[str, list[str]]:
    metadata: dict[str, list[str]] = {}
    for key, value in (*(outcome.initial_metadata() or ()), *(outcome.trailing_metadata() or ())):
        text = base64_text(value) if isinstance(value, bytes) else value
        metadata.setdefault(key, []).append(text)
    metadata["grpc-status"] = [str(code.value[0])]
    metadata["grpc-message"] = [details]
    return metadata


def _content_renderer(
    code: grpc.StatusCode, output_type: Descriptor, headers: dict[str, list[str]]
) -> Callable[[bytes], str | None] | None:
    if code == grpc.StatusCode.OK:
        return partial(_render_message, output_type)
    if "grpc-status-details-bin" in headers:
        details = base64.b64decode(headers["grpc-status-details-bin"][0])
        # An error has no message, so its status details show in its place.
        return lambda _: _render_message(status_pb2.Status.DESCRIPTOR, details)
    return None


def _render_message(descriptor: Descriptor, data: bytes) -> str | None:
    try:
        decoded = message_factory.GetMessageClass(descriptor).FromString(data)
        rendered = message_to_json(decoded, descriptor.file.pool)
        return json.dumps(rendered, indent=2, ensure_ascii=False)
    except (message.DecodeError, json_format.Error, ValueError):
        # Shown as binary when it does not decode or holds a value JSON cannot express.
        return None


def serialize_message(context: SerializationContext, body: Body) -> dict[str, bytes]:
    # Registered only to mark the media type as sendable; a call encodes its request message without it.
    raise NotImplementedError


def prepare_target(
    url: str, verify: bool | str, headers: dict[str, str], *, uses_proxy: bool, auth: tuple[str, str] | None
) -> tuple[str, bool]:
    """Address and TLS mode of `url`, with basic auth added to `headers`."""
    if auth is not None:
        headers.setdefault("authorization", requests.auth._basic_auth_str(*auth))
    return parse_target(url, verify, uses_proxy=uses_proxy)


def create_channel(
    address: str,
    tls: bool,
    verify: bool | str,
    cert: str | tuple[str, str] | None,
    options: tuple[tuple[str, int], ...] = CHANNEL_OPTIONS,
) -> grpc.Channel:
    if tls:
        return grpc.secure_channel(address, _credentials(verify, cert), options=options)
    return grpc.insecure_channel(address, options=options)


def _credentials(verify: bool | str, cert: str | tuple[str, str] | None) -> grpc.ChannelCredentials:
    # `True` trusts the CA roots bundled with the gRPC library, not the system trust store.
    root_certificates = Path(verify).read_bytes() if isinstance(verify, str) else None
    if cert is None:
        private_key = certificate_chain = None
    elif isinstance(cert, str):
        # One file holding both, as `requests` accepts.
        private_key = certificate_chain = Path(cert).read_bytes()
    else:
        certificate_chain, private_key = Path(cert[0]).read_bytes(), Path(cert[1]).read_bytes()
    return grpc.ssl_channel_credentials(root_certificates, private_key, certificate_chain)


def _is_reachable(
    address: str, tls: bool, verify: bool | str, cert: str | tuple[str, str] | None, timeout: float
) -> bool:
    # A new connection, since the one a dropped call used may still look connected for a moment afterwards.
    with create_channel(address, tls, verify, cert, options=PROBE_CHANNEL_OPTIONS) as channel:
        return _is_ready(channel, timeout)


def accepts_tls(address: str) -> bool:
    """Whether the server at `address` completes a TLS handshake, whatever certificate it presents."""
    parts = urlsplit(f"//{address}")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        # gRPC targets without a port use 443.
        with socket.create_connection((parts.hostname, parts.port or 443), timeout=TLS_CHECK_TIMEOUT) as sock:
            context.wrap_socket(sock, server_hostname=parts.hostname).close()
    except (OSError, ValueError):
        return False
    return True


def _unavailable_error(details: str, *, address: str, tls: bool, base_url: str, responded: bool) -> OSError:
    """Why a call to a server that is not there failed, as the network error `requests` would wrap."""
    failed_to_connect = "failed to connect" in details.lower()
    if any(marker in details for marker in TLS_FAILURE_MARKERS):
        return ConnectionError(TLS_FAILED.format(address=address, details=details))
    # Once the server has responded, a call that did not fail on reconnecting reached it and may be
    # what brought it down; gRPC's own message is the only sign of a call retried on a new connection.
    if responded and not failed_to_connect:
        return ConnectionAbortedError(f"Connection aborted. {details}")
    # A port proxy accepts the connection even when the server behind it is gone, then resets it.
    if failed_to_connect and "connection reset by peer" in details.lower():
        return ConnectionResetError(f"Connection reset. {details}")
    if hint := connection_configuration_hint(address, tls, details):
        return ConnectionError(f"{details}. {hint}")
    return ConnectionRefusedError(f"Failed to connect to {base_url}: {details}")


def connection_configuration_hint(address: str, tls: bool, details: str) -> str | None:
    normalized = details.lower()
    # A server without HTTP/2 responds to the connection preface with an HTTP/1 response.
    if "trying to connect an http1.x server" in normalized:
        return GRPC_EXPECTED
    # A plaintext connection to a server that speaks TLS closes without a handshake error.
    if not tls and accepts_tls(address):
        return TLS_EXPECTED.format(address=address)
    # A server that requires a client certificate closes the connection right after the handshake.
    if tls and any(closed in normalized for closed in CLOSED_CONNECTION_DETAILS) and accepts_tls(address):
        return MTLS_EXPECTED
    # Any other server that is not TLS and responds with something other than HTTP/2 speaks another protocol.
    if "expected settings frame as the first frame" in normalized:
        return GRPC_EXPECTED
    return None


def _is_ready(channel: grpc.Channel, timeout: float) -> bool:
    event = threading.Event()
    reachable = False

    def on_state_change(state: grpc.ChannelConnectivity) -> None:
        nonlocal reachable
        if state in (grpc.ChannelConnectivity.READY, grpc.ChannelConnectivity.TRANSIENT_FAILURE):
            reachable = state == grpc.ChannelConnectivity.READY
            event.set()

    channel.subscribe(on_state_change, try_to_connect=True)
    try:
        # A connection gets as long as a call to set up, so a slow network or a busy server does not read as down.
        event.wait(timeout)
        return reachable
    finally:
        channel.unsubscribe(on_state_change)
