import os
import platform
import socket
import ssl
import subprocess
import sys
from collections.abc import Callable
from http.client import RemoteDisconnected, parse_headers

import pytest
import requests
import trustme
from flask import jsonify, request
from urllib3.exceptions import ProtocolError

import schemathesis
from schemathesis.core.time_budget import BudgetExpired, TimeBudget
from schemathesis.transport.requests import _is_dropped_before_response
from test.apps.catalog.soap.orders import RequiredLogin, calculator_wsdl
from test.fixtures.app_runner import accept_connections

pytestmark = pytest.mark.skipif(
    platform.system() == "Windows", reason="conn.close() on Windows does not raise ConnectionError on the client side"
)

KEEP_ALIVE_OK = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"


def serve_tcp(handle: Callable[[socket.socket, socket.socket], None]) -> tuple[int, list[socket.socket]]:
    listener = socket.create_server(("127.0.0.1", 0))
    accepted: list[socket.socket] = []

    def serve(connection: socket.socket) -> None:
        accepted.append(connection)
        with connection:
            handle(connection, listener)

    accept_connections(listener, serve)
    return listener.getsockname()[1], accepted


@pytest.fixture
def post_case(ctx):
    operation = ctx.openapi.load_operation("POST /items")
    return operation.Case()


def test_request_after_crash_on_same_connection(ctx):
    api = ctx.openapi.apps.crash_closes_connection()
    schema = schemathesis.openapi.from_url(api.schema_url)
    case = schema["/api/crash"]["POST"].Case(body={})
    with requests.Session() as session:
        assert [case.call(session=session).status_code for _ in range(3)] == [500, 500, 500]


@pytest.mark.parametrize("custom_adapter", [False, True], ids=["default-adapters", "custom-adapter"])
def test_request_dropped_on_fresh_connection_is_not_resent(post_case, custom_adapter):
    port, accepted = serve_tcp(lambda connection, listener: connection.recv(65536))
    with requests.Session() as session:
        if custom_adapter:
            session.mount("custom://", requests.adapters.BaseAdapter())
        for _ in range(3):
            with pytest.raises(requests.ConnectionError):
                post_case.call(base_url=f"http://127.0.0.1:{port}", session=session)
        session.adapters.pop("custom://", None)
    assert len(accepted) == 3


def test_request_retries_reconnect_until_exhausted(post_case):
    port, accepted = serve_tcp(lambda connection, listener: connection.recv(65536))
    post_case.operation.schema.config.request_retries = 1
    with pytest.raises(requests.ConnectionError):
        post_case.call(base_url=f"http://127.0.0.1:{port}")
    assert len(accepted) == 2


def test_failed_resend_raises_the_original_error(post_case):
    def respond_once_then_die(connection, listener):
        connection.recv(65536)
        connection.sendall(KEEP_ALIVE_OK)
        connection.recv(65536)
        listener.close()

    port, accepted = serve_tcp(respond_once_then_die)
    with requests.Session() as session:
        assert post_case.call(base_url=f"http://127.0.0.1:{port}", session=session).status_code == 200
        with pytest.raises(requests.ConnectionError) as exc_info:
            post_case.call(base_url=f"http://127.0.0.1:{port}", session=session)
    assert len(accepted) == 1
    reason = exc_info.value.args[0]
    assert isinstance(reason, ProtocolError)
    assert isinstance(reason.args[1], RemoteDisconnected)


def test_request_resent_on_a_fresh_connection_has_a_new_ws_security_login():
    login = RequiredLogin(username="alice", password="secret")

    def drop_second_request(connection, listener):
        with connection.makefile("rb") as stream:
            while stream.readline():
                login.check(stream.read(int(parse_headers(stream)["Content-Length"])))
                if len(login.outcomes) == 2:
                    break
                connection.sendall(KEEP_ALIVE_OK)

    port, _ = serve_tcp(drop_second_request)
    config = schemathesis.Config.from_dict({"auth": login.config})
    schema = schemathesis.soap.from_file(calculator_wsdl("http://localhost/soap"), config=config)
    case = schema["Calculator"]["Add"].Case(body={"scale": 1})
    with requests.Session() as session:
        for _ in range(2):
            assert case.call(base_url=f"http://127.0.0.1:{port}", session=session).status_code == 200
    assert login.outcomes == ["accepted"] * 3


def test_tls_failure_mid_body_is_not_a_read_timeout(post_case):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    trustme.CA().issue_cert("127.0.0.1").configure_cert(context)

    def break_tls_mid_body(connection, listener):
        with context.wrap_socket(connection, server_side=True) as tls:
            tls.recv(65536)
            tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 20\r\n\r\n{")
            # Plain bytes in the encrypted stream are not a valid TLS record
            os.write(tls.fileno(), b"not a TLS record" * 4)

    port, _ = serve_tcp(break_tls_mid_body)
    with pytest.raises(requests.exceptions.SSLError):
        post_case.call(base_url=f"https://127.0.0.1:{port}", verify=False)


def test_session_with_non_http_adapter_mount_still_sends_request(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    case = schema["/api/success"]["GET"].Case()
    with requests.Session() as session:
        session.mount("custom://", requests.adapters.BaseAdapter())
        assert case.call(session=session).status_code == 200
        session.adapters.pop("custom://")


def test_login_in_session_sent_with_overlapping_calls(ctx, app_runner):
    app = ctx.openapi.make_flask_app(
        {path: {"get": {"responses": {"200": {"description": "OK"}}}} for path in ("/outer", "/inner")}
    )
    session = requests.Session()
    session.auth = ("user", "pass")

    @app.route("/outer")
    def outer():
        # Sent while the session is still busy with the outer request.
        inner = schema["/inner"]["GET"].Case().call(session=session)
        return jsonify([request.authorization.username, *inner.json()])

    @app.route("/inner")
    def inner():
        return jsonify([request.authorization and request.authorization.username])

    schema = schemathesis.openapi.from_url(app_runner.openapi_url(app))

    assert schema["/outer"]["GET"].Case().call(session=session).json() == ["user", "user"]
    assert session.auth == ("user", "pass")


@pytest.mark.parametrize(
    "reason_type",
    [RemoteDisconnected, ConnectionResetError, BrokenPipeError, ConnectionAbortedError],
    ids=["remote_disconnected", "connection_reset", "broken_pipe", "connection_aborted"],
)
def test_dropped_before_response(reason_type):
    error = requests.ConnectionError(ProtocolError("Connection aborted.", reason_type("Connection dropped")))
    assert _is_dropped_before_response(error)


@pytest.mark.parametrize(
    "error",
    [requests.ConnectionError(), requests.ConnectionError(ProtocolError("Response ended prematurely"))],
    ids=["no-reason", "protocol-error-without-cause"],
)
def test_not_dropped_before_response(error):
    assert not _is_dropped_before_response(error)


# Workers pick the transport on their first call; a concurrent first import of an unused async stack can fail.
def test_http_transport_does_not_import_asgi_client():
    probe = "import sys, schemathesis.transport; schemathesis.transport.get(None); print('anyio' in sys.modules)"
    output = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout
    assert output.strip() == "False"


@pytest.mark.parametrize("timeout", [None, 1, (1, 1)], ids=["none", "single", "connect-and-read"])
def test_no_request_starts_without_time_left(ctx, timeout):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.time_budget = TimeBudget(limit=0)
    with pytest.raises(BudgetExpired):
        schema["/api/success"]["GET"].Case().call(timeout=timeout)
    assert api.requests == []
