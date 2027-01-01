import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated

import anyio
import pytest
import requests
from anyio.from_thread import BlockingPortal
from fastapi import Cookie, FastAPI, Header, Request
from fastapi.responses import PlainTextResponse
from hypothesis import Phase
from pydantic import BaseModel

import schemathesis
from schemathesis.core.errors import get_request_error_message
from schemathesis.python.asgi import ASGIClient, shutdown_lifespans
from test.utils import run_given

TEXT_PLAIN = [(b"content-type", b"text/plain")]


async def send_response(send, body=b"", *, headers=None):
    await send({"type": "http.response.start", "status": 200, "headers": headers or []})
    await send({"type": "http.response.body", "body": body})


async def echo_scope_app(scope, receive, send):
    payload = repr({"server": scope["server"], "headers": scope["headers"]}).encode()
    await send_response(send, payload, headers=TEXT_PLAIN)


async def streaming_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"first-", "more_body": True})
    await send({"type": "http.response.body", "body": b"second", "more_body": True})
    await send({"type": "http.response.body", "body": b""})


async def echo_body_app(scope, receive, send):
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body", False):
            break
    await send_response(send, body, headers=TEXT_PLAIN)


async def echo_path_app(scope, receive, send):
    payload = f"{scope['path']}|{scope['query_string'].decode()}".encode()
    await send_response(send, payload, headers=TEXT_PLAIN)


async def echo_header_app(scope, receive, send):
    value = dict(scope["headers"]).get(b"x-token", b"")
    await send_response(send, value, headers=TEXT_PLAIN)


async def latin1_response_header_app(scope, receive, send):
    disposition = 'attachment; filename="café.pdf"'.encode("latin-1")
    headers = [(b"content-type", b"text/plain"), (b"content-disposition", disposition)]
    await send_response(send, headers=headers)


async def unknown_status_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 599, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def set_cookie_app(scope, receive, send):
    headers = [(b"content-type", b"text/plain"), (b"set-cookie", b"a=1; Path=/"), (b"set-cookie", b"b=2; Path=/")]
    await send_response(send, headers=headers)


async def trailers_app(scope, receive, send):
    start = {
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"content-type", b"text/plain")],
        "trailers": True,
    }
    await send(start)
    await send({"type": "http.response.body", "body": b"payload"})
    await send({"type": "http.response.trailers", "headers": [(b"x-checksum", b"abc")], "more_trailers": False})


def test_streaming_response():
    assert ASGIClient(streaming_app).get("/stream").text == "first-second"


@pytest.mark.parametrize(
    ("body", "expected"),
    [(b"raw-bytes", "raw-bytes"), ("text-body", "text-body"), (None, "")],
    ids=["bytes", "string", "empty"],
)
def test_request_body(body, expected):
    assert ASGIClient(echo_body_app).post("/echo", data=body).text == expected


@pytest.mark.parametrize("chunks", [[b"one-", b"two-", b"three"], ["one-", "two-", "three"]], ids=["bytes", "string"])
def test_generator_request_body(chunks):
    body = (chunk for chunk in chunks)
    assert ASGIClient(echo_body_app).post("/echo", data=body).text == "one-two-three"


def test_unknown_status_code_has_no_reason():
    response = ASGIClient(unknown_status_app).get("/odd")
    assert (response.status_code, response.reason) == (599, "")


def test_multiple_set_cookie_headers():
    assert ASGIClient(set_cookie_app).get("/cookies").cookies.get_dict() == {"a": "1", "b": "2"}


def test_response_trailers_are_ignored():
    assert ASGIClient(trailers_app).get("/trailers").text == "payload"


@pytest.mark.parametrize(
    ("base_url", "expected_host", "expected_port"),
    [("http://testserver", b"testserver", 80), ("http://testserver:8080", b"testserver:8080", 8080)],
    ids=["default-port", "explicit-port"],
)
def test_host_header(base_url, expected_host, expected_port):
    body = ASGIClient(echo_scope_app, base_url=base_url).get("/x").text
    assert f"(b'host', {expected_host!r})" in body
    assert f"'server': ['testserver', {expected_port}]" in body


def test_caller_provided_host_header_wins():
    body = ASGIClient(echo_scope_app).get("/x", headers={"Host": "example.com"}).text
    assert "(b'host', b'example.com')" in body
    assert "b'testserver'" not in body


def test_header_value_uses_the_wire_encoding(app_runner):
    headers = {"X-Token": "clé"}
    port = app_runner.run_asgi_app(echo_header_app)
    over_http = requests.get(f"http://127.0.0.1:{port}/x", headers=headers).content
    assert ASGIClient(echo_header_app).get("/x", headers=headers).content == over_http == b"cl\xe9"


def test_header_value_outside_the_wire_encoding_is_rejected(app_runner):
    headers = {"X-Token": "日本"}
    port = app_runner.run_asgi_app(echo_header_app)
    with pytest.raises(UnicodeEncodeError):
        requests.get(f"http://127.0.0.1:{port}/x", headers=headers)
    with pytest.raises(UnicodeEncodeError):
        ASGIClient(echo_header_app).get("/x", headers=headers)


def test_response_header_value_uses_the_wire_encoding(app_runner):
    port = app_runner.run_asgi_app(latin1_response_header_app)
    over_http = requests.get(f"http://127.0.0.1:{port}/x").headers["Content-Disposition"]
    in_process = ASGIClient(latin1_response_header_app).get("/x").headers["Content-Disposition"]
    assert in_process == over_http == 'attachment; filename="café.pdf"'


@pytest.mark.parametrize("url", ["/echo?a=1", b"/echo?a=1"], ids=["string", "bytes"])
def test_relative_url_resolved_against_base_url(url):
    assert ASGIClient(echo_path_app).request("GET", url).text == "/echo|a=1"


def test_close_does_not_fail():
    client = ASGIClient(echo_body_app)
    client.get("/echo")
    client.close()


def test_receive_after_response_reports_disconnect():
    seen = []

    async def app(scope, receive, send):
        seen.append((await receive())["type"])
        await send_response(send)
        seen.append((await receive())["type"])

    ASGIClient(app).get("/x")
    assert seen == ["http.request", "http.disconnect"]


def test_application_without_response_is_reported():
    async def app(scope, receive, send):
        return

    with pytest.raises(AssertionError, match="did not return a response"):
        ASGIClient(app).get("/x")


def test_startup_failure_reported_to_every_caller():
    attempts = []

    async def app(scope, receive, send):
        message = await receive()
        if message["type"] == "lifespan.startup":
            attempts.append(1)
            await send({"type": "lifespan.startup.failed", "message": "nope"})
            raise RuntimeError("startup exploded")

    for _ in range(3):
        with pytest.raises(RuntimeError, match="startup exploded"), ASGIClient(app):
            pass
    assert attempts == [1]


def test_startup_failure_traceback_does_not_grow():
    async def app(scope, receive, send):
        await receive()
        raise RuntimeError("startup exploded")

    lengths = []
    for _ in range(4):
        with pytest.raises(RuntimeError, match="startup exploded") as caught, ASGIClient(app):
            pass
        lengths.append(len(caught.traceback))
        assert caught.traceback[-1].name == "app"
    assert lengths[1] == lengths[3], lengths


def test_reproduction_command_only_for_errors_of_a_started_application():
    settings = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        settings["database"]
        yield

    async def users():
        return settings["table"]

    app, never_started = FastAPI(lifespan=lifespan), FastAPI(lifespan=lifespan)
    app.get("/users")(users)
    case = schemathesis.openapi.from_dict(app.openapi())["/users"]["GET"].Case()

    def call(target):
        with pytest.raises(KeyError) as caught:
            case.call(app=target)
        return caught.value.args, getattr(caught.value, "__notes__", [])

    errors = [call(app), call(app)]
    shutdown_lifespans()
    errors.append(call(never_started))
    settings["database"] = "sqlite"
    errors.append(call(app))
    shutdown_lifespans()
    assert errors == [
        (("database",), []),
        (("database",), []),
        (("database",), []),
        (("table",), ["\nReproduce with:\n\n    curl -X GET http://localhost/users"]),
    ]


# Python discards a `KeyboardInterrupt` raised in a weakref callback or finalizer, so the signal needs a fixed place.
@contextmanager
def interrupt_startup_after(is_ready):
    def interrupt(frame, event, arg):
        if (
            event == "return"
            and frame.f_code is BlockingPortal.start_task_soon.__code__
            and frame.f_back.f_code is BlockingPortal.call.__code__
        ):
            sys.setprofile(None)
            assert is_ready.wait(timeout=30)
            signal.raise_signal(signal.SIGINT)

    sys.setprofile(interrupt)
    try:
        yield
    finally:
        sys.setprofile(None)


def test_application_starts_again_after_interrupted_startup():
    startups = []
    is_starting = threading.Event()

    async def app(scope, receive, send):
        await receive()
        startups.append(1)
        if len(startups) == 1:
            is_starting.set()
            await anyio.sleep(5)
            return
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})

    def load():
        with ASGIClient(app):
            pass

    with pytest.raises(KeyboardInterrupt), interrupt_startup_after(is_starting):
        load()
    # A `KeyboardInterrupt` raised in the main thread would stop the whole test session.
    with ThreadPoolExecutor() as executor:
        assert executor.submit(load).exception() is None
    shutdown_lifespans()
    assert startups == [1, 1]


# Ctrl-C lands when the application is already scheduled but nothing waits for its startup yet.
def test_application_interrupted_before_its_startup_is_cancelled():
    is_finished = threading.Event()

    async def app(scope, receive, send):
        try:
            with anyio.move_on_after(10):
                await receive()
        finally:
            is_finished.set()

    def interrupt_once_scheduled(frame, event, arg):
        if event == "return" and frame.f_code is BlockingPortal.start_task_soon.__code__:
            sys.setprofile(None)
            signal.raise_signal(signal.SIGINT)

    sys.setprofile(interrupt_once_scheduled)
    try:
        with pytest.raises(KeyboardInterrupt), ASGIClient(app):
            pass
    finally:
        sys.setprofile(None)
    assert is_finished.wait(timeout=5)


# Ctrl-C lands right after the application started.
def test_application_started_before_an_interrupt_is_shut_down():
    messages = []
    is_started = threading.Event()

    async def app(scope, receive, send):
        messages.append((await receive())["type"])
        await send({"type": "lifespan.startup.complete"})
        await anyio.sleep(0)
        is_started.set()
        with anyio.move_on_after(10):
            messages.append((await receive())["type"])
            await send({"type": "lifespan.shutdown.complete"})

    with pytest.raises(KeyboardInterrupt), interrupt_startup_after(is_started), ASGIClient(app):
        pass
    shutdown_lifespans()
    assert messages == ["lifespan.startup", "lifespan.shutdown"]


def test_shutdown_failure_at_interpreter_exit_is_silent():
    source = """
from contextlib import asynccontextmanager
from fastapi import FastAPI
from schemathesis.core.errors import get_request_error_message
from schemathesis.python.asgi import ASGIClient, shutdown_lifespans

@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    raise RuntimeError("shutdown exploded")

app = FastAPI(lifespan=lifespan)

@app.get("/ping")
async def ping():
    return {"ok": True}

with ASGIClient(app) as client:
    assert client.get("/ping").status_code == 200
print("done")
"""
    result = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True)
    assert result.returncode == 0
    assert result.stdout.strip() == "done"
    assert "shutdown exploded" not in result.stderr


def test_interpreter_exit_after_an_interrupt_in_the_application_adds_no_errors():
    source = """
from schemathesis.python.asgi import ASGIClient

async def app(scope, receive, send):
    if scope["type"] == "http":
        raise KeyboardInterrupt

try:
    ASGIClient(app).get("/ping")
except KeyboardInterrupt:
    print("done")
"""
    result = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=30)
    assert (result.returncode, result.stdout.strip()) == (0, "done"), result.stderr
    assert "RuntimeError" not in result.stderr


# A worker abandoned by a second Ctrl-C keeps sending requests while the exit shuts the application down.
def test_application_started_during_interpreter_exit_does_not_block_it():
    source = """
import threading
from contextlib import asynccontextmanager
import anyio
from fastapi import FastAPI
from schemathesis.python.asgi import ASGIClient

is_stopping = threading.Event()
is_started_again = threading.Event()

@asynccontextmanager
async def lifespan(_: FastAPI):
    if is_stopping.is_set():
        is_started_again.set()
        yield
    else:
        yield
        is_stopping.set()
        await anyio.to_thread.run_sync(is_started_again.wait)

app = FastAPI(lifespan=lifespan)

def send_after_shutdown_began():
    is_stopping.wait()
    with ASGIClient(app):
        pass

with ASGIClient(app):
    pass
threading.Thread(target=send_after_shutdown_began, daemon=True).start()
print("done")
"""
    result = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=30)
    assert (result.returncode, result.stdout.strip()) == (0, "done"), result.stderr


def test_truncated_body_reports_a_transport_error():
    async def app(scope, receive, send):
        headers = [(b"content-type", b"text/plain"), (b"content-length", b"100")]
        await send_response(send, b"short", headers=headers)

    with pytest.raises(requests.exceptions.RequestException):
        ASGIClient(app).get("/truncated")


def test_lifespan_starts_once_under_concurrent_access():
    startups = []
    barrier = threading.Barrier(8)

    async def app(scope, receive, send):
        message = await receive()
        if message["type"] == "lifespan.startup":
            startups.append(1)
            await send({"type": "lifespan.startup.complete"})
            return
        await send_response(send)

    def worker():
        barrier.wait()
        with ASGIClient(app) as client:
            assert client.get("/x").status_code == 200

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert startups == [1]


@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
def test_concurrent_callers_wait_for_startup(fails):
    startup_began = threading.Event()
    release = threading.Event()
    ready = threading.Event()
    outcomes = []

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            startup_began.set()
            await anyio.to_thread.run_sync(release.wait)
            if fails:
                await send({"type": "lifespan.startup.failed", "message": "nope"})
                return
            ready.set()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        await send({"type": "http.response.start", "status": 200 if ready.is_set() else 503, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    def worker(entering):
        entering.set()
        try:
            with ASGIClient(app) as client:
                started = ready.is_set()
                outcomes.append((started, client.get("/x").status_code))
        except RuntimeError as exc:
            outcomes.append(str(exc))

    signals = [threading.Event() for _ in range(4)]
    threads = [threading.Thread(target=worker, args=(entering,)) for entering in signals]
    threads[0].start()
    startup_began.wait()
    for thread in threads[1:]:
        thread.start()
    for entering in signals:
        entering.wait()
    release.set()
    for thread in threads:
        thread.join()
    shutdown_lifespans()

    assert outcomes == (["nope"] * 4 if fails else [(True, 200)] * 4)


def test_lifespan_task_ending_after_startup_shuts_down_cleanly():
    async def app(scope, receive, send):
        message = await receive()
        if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
            return
        await send_response(send)

    with ASGIClient(app) as client:
        assert client.get("/x").status_code == 200
    shutdown_lifespans()


def test_application_without_lifespan_support():
    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        await send_response(send, b"ok")

    with ASGIClient(app) as client:
        assert client.get("/x").text == "ok"
    shutdown_lifespans()


def test_application_refusing_the_lifespan_scope_is_served():
    async def app(scope, receive, send):
        if scope["type"] != "http":
            raise ValueError("Django can only handle ASGI/HTTP connections, not lifespan.")
        await send_response(send, b"ok")

    with ASGIClient(app) as client:
        assert client.get("/x").text == "ok"
    shutdown_lifespans()


def test_startup_crash_after_the_first_lifespan_message_is_reported():
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            raise RuntimeError("db unavailable")
        await send_response(send, b"served")

    with pytest.raises(RuntimeError, match="db unavailable"), ASGIClient(app):
        pass


def test_startup_failure_message_stops_the_client():
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.failed", "message": "db unavailable"})
            return
        await send_response(send, b"served")

    with pytest.raises(RuntimeError, match="db unavailable"), ASGIClient(app):
        pass


def test_lifespan_crash_after_startup_is_reported():
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            raise RuntimeError("background lifespan crash")
        await send_response(send, b"ok")

    with ASGIClient(app):
        pass
    with pytest.raises(RuntimeError, match="background lifespan crash"):
        shutdown_lifespans()


def test_failure_after_shutdown_complete_is_reported():
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            raise RuntimeError("post-complete cleanup failure")
        await send_response(send, b"ok")

    with ASGIClient(app):
        pass
    with pytest.raises(RuntimeError, match="post-complete cleanup failure"):
        shutdown_lifespans()


def test_lifespan_ending_on_shutdown_without_reply_is_silent():
    shutdowns = []

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            shutdowns.append((await receive())["type"])
            return
        await send_response(send, b"ok")

    with ASGIClient(app) as client:
        assert client.get("/x").text == "ok"
    shutdown_lifespans()
    assert shutdowns == ["lifespan.shutdown"]


@pytest.mark.parametrize("base_url", ["http://[::1]:8000", "http://user:pass@testserver"], ids=["ipv6", "userinfo"])
def test_unusual_netloc(base_url):
    assert ASGIClient(echo_path_app, base_url=base_url).get("/x?a=1").text == "/x|a=1"


def test_entered_client_survives_an_external_shutdown():
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    scope["state"]["db"] = "connected"
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await send_response(send, scope["state"].get("db", "MISSING").encode())

    with ASGIClient(app) as client:
        assert client.get("/x").text == "connected"
        shutdown_lifespans()
        assert client.get("/x").text == "connected"


def test_every_failing_shutdown_is_reported():
    def make(name):
        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
                raise RuntimeError(f"{name} shutdown failed")
            await send_response(send)

        return app

    for app in (make("first"), make("second")):
        with ASGIClient(app):
            pass

    with pytest.raises(BaseExceptionGroup) as info:
        shutdown_lifespans()
    assert sorted(str(error) for error in info.value.exceptions) == [
        "first shutdown failed",
        "second shutdown failed",
    ]


def test_slow_application_times_out():
    async def app(scope, receive, send):
        await anyio.sleep(30)

    with pytest.raises(requests.exceptions.ReadTimeout) as info:
        ASGIClient(app).get("/slow", timeout=0.25)
    assert get_request_error_message(info.value) == "Read timed out after 0.25 seconds"


@pytest.mark.hypothesis_nested
def test_cookies(ctx):
    app = FastAPI()

    @app.get("/cookies")
    def cookies(token: str = Cookie(None)):
        return {"token": token}

    operation = ctx.openapi.load_operation(
        "GET /cookies",
        {
            "parameters": [ctx.openapi.parameter("cookie", "token", {"type": "string", "enum": ["test"]})],
        },
    )

    strategy = operation.as_strategy()

    @run_given(case=strategy, max_examples=3)
    def test(case):
        response = case.call(app=app)
        assert response.status_code == 200
        assert response.json() == {"token": "test"}


def assert_accepts_data_without_null_bytes(app):
    schema = schemathesis.openapi.from_asgi("/openapi.json", app=app)
    schema.config.generation.update(allow_x00=False)

    strategy = schema["/data"]["POST"].as_strategy()

    @run_given(case=strategy, max_examples=50, phases=[Phase.generate])
    def test(case):
        response = case.call()
        assert response.status_code == 200
        assert response.json() == {"success": True}


@pytest.mark.hypothesis_nested
def test_null_byte():
    app = FastAPI()

    class Payload(BaseModel):
        name: str

    @app.post("/data")
    def post_create(payload: Payload):
        payload = payload.model_dump()
        assert "\x00" not in payload["name"]
        return {"success": True}

    assert_accepts_data_without_null_bytes(app)


@pytest.mark.hypothesis_nested
def test_null_byte_in_headers():
    app = FastAPI()

    @app.post("/data")
    def operation(x_header: Annotated[str, Header()], x_cookie: Annotated[str, Cookie()]):
        assert "\x00" not in x_header
        assert "\x00" not in x_cookie
        return {"success": True}

    assert_accepts_data_without_null_bytes(app)


def test_base_url(ctx):
    # See GH-1366
    operation = ctx.openapi.load_operation(
        "GET /foo",
        version="3.0.3",
        servers=[{"url": "https://example.org/v1"}],
    )

    app = FastAPI()

    @app.get("/v1/foo")
    def read_root():
        return {"Hello": "World"}

    strategy = operation.as_strategy()

    @run_given(case=strategy, max_examples=1)
    def test(case):
        response = case.call(app=app)
        assert response.status_code == 200


def test_schema_and_generated_requests_share_one_host():
    # A `Host`-validating app must not have to allow one host for loading and another for the run.
    app = FastAPI()
    seen = []

    @app.middleware("http")
    async def record_host(request, call_next):
        seen.append(request.headers["host"])
        return await call_next(request)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    @run_given(case=schema["/ping"]["GET"].as_strategy(), max_examples=1, phases=[Phase.generate])
    def test(case):
        assert case.call().status_code == 200

    assert seen == ["testserver", "testserver"]


def test_head_operation():
    app = FastAPI()

    @app.head("/ping")
    async def ping():
        return PlainTextResponse("pong")

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    @run_given(case=schema["/ping"]["HEAD"].as_strategy(), max_examples=1)
    def test(case):
        response = case.call()
        assert response.status_code == 200
        assert response.content == b""


def test_application_rejecting_weak_references():
    # Hand-written ASGI apps may use `__slots__`, which makes them unusable as weak-reference targets.
    class Application:
        __slots__ = ()

        async def __call__(self, scope, receive, send):
            if scope["type"] == "lifespan":
                while True:
                    message = await receive()
                    if message["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif message["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return
            await send_response(send, b"ok", headers=TEXT_PLAIN)

    with ASGIClient(Application()) as client:
        assert client.get("http://testserver/health").text == "ok"


@pytest.mark.hypothesis_nested
def test_lifespan_state():
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield {"db": "connected"}

    app = FastAPI(lifespan=lifespan)

    @app.get("/state/{name}")
    async def read_state(request: Request, name: str):
        return {"db": request.state.db}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    @run_given(case=schema["/state/{name}"]["GET"].as_strategy(), max_examples=2, phases=[Phase.generate])
    def test(case):
        assert case.call().json() == {"db": "connected"}


@pytest.mark.hypothesis_nested
def test_caller_provided_session_is_used():
    app = FastAPI()

    @app.get("/echo")
    async def echo(x_custom: Annotated[str, Header()] = "MISSING"):
        return {"header": x_custom}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    client = ASGIClient(app)
    client.headers["x-custom"] = "from-session"

    @run_given(case=schema["/echo"]["GET"].as_strategy(), max_examples=1, phases=[Phase.generate])
    def test(case):
        assert case.call(session=client).json() == {"header": "from-session"}


def test_curl_command_names_the_host_the_request_used():
    # A reproduction naming a host the run never used cannot reproduce a `Host`-validating rejection.
    app = FastAPI()

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    @run_given(case=schema["/ping"]["GET"].as_strategy(), max_examples=1, phases=[Phase.generate])
    def test(case):
        response = case.call()
        assert case.as_curl_command() == f"curl -X GET {response.request.url}"
