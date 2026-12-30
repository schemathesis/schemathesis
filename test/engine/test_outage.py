import platform
import threading

import pytest
import requests

import schemathesis
from schemathesis.core.time_budget import BudgetExpired, TimeBudget
from schemathesis.core.transport import Response
from schemathesis.engine.control import ExecutionControl
from schemathesis.engine.errors import is_connection_refused
from schemathesis.engine.health import HealthState
from schemathesis.engine.outage import (
    CONFIRMATION_ATTEMPTS,
    REPORTED_REQUESTS,
    SERVER_LABEL,
    ServerMonitor,
    ServerStatus,
)
from schemathesis.engine.run import PhaseName
from test.apps.catalog.grpc.descriptors import load
from test.utils import refusing_url

pytestmark = [
    # An unused loopback port on Windows times out instead of refusing, leaving no refusal to classify.
    pytest.mark.skipif(platform.system() == "Windows", reason="Unused ports do not refuse connections"),
    pytest.mark.usefixtures("short_restart_timeout"),
]


@pytest.fixture
def operation(ctx):
    schema = ctx.openapi.load_schema({"/users": {"get": {}}})
    with refusing_url() as url:
        schema.config.update(base_url=url)
        yield schema["/users"]["get"]


def operation_behind_proxy(ctx, app_runner, *, resets):
    """An operation of a server that looks crashed to the first `resets` checks."""
    port = app_runner.run_flask_app(ctx.openapi.make_flask_app({"/users": {"get": {}}}))
    schema = ctx.openapi.load_schema({"/users": {"get": {}}})
    schema.config.update(base_url=f"http://127.0.0.1:{app_runner.run_port_proxy(port, resets=resets)}")
    return schema["/users"]["get"]


def respond(case, elapsed=0.1):
    request = requests.Request("GET", f"{case.operation.base_url}/users")
    return Response(status_code=200, headers={}, content=b"", request=request, elapsed=elapsed, verify=True)


def time_out(case):
    raise requests.ReadTimeout("Read timed out", request=requests.Request("GET", f"{case.operation.base_url}/users"))


def refusal(base_url):
    with pytest.raises(requests.ConnectionError) as exc:
        requests.get(f"{base_url}/users", timeout=1)
    return exc.value


def refusal_before_restart(case):
    # A real request would reach the server that is back already.
    request = requests.Request("GET", f"{case.operation.base_url}/users").prepare()
    return requests.ConnectionError(ConnectionRefusedError("Connection refused"), request=request)


def expected_message(operation, cases):
    noun = "request" if len(cases) == 1 else "requests"
    commands = "\n\n".join(f"    {case.as_curl_command(headers={}, verify=True)}" for case in cases)
    return f"{operation.base_url} stopped responding. Last {noun} before it went away:\n\n{commands}"


# Returns once the monitor tracks the request, which stays in flight until `release` is set.
def hang(monitor, case, release):
    entered = threading.Event()

    def send():
        entered.set()
        release.wait(timeout=5)
        return respond(case)

    worker = threading.Thread(target=lambda: monitor.track(case, send, transport_kwargs={}))
    worker.start()
    assert entered.wait(timeout=5)
    return worker


def test_outage_lists_the_newest_requests_in_send_order(operation):
    monitor = ServerMonitor()
    cases = [operation.Case(query={"q": str(index)}) for index in range(REPORTED_REQUESTS + 2)]
    for case in cases:
        monitor.track(case, lambda case=case: respond(case), transport_kwargs={})

    assert monitor.check_status(refusal(operation.base_url)) is ServerStatus.DOWN

    report = monitor.outage_error(PhaseName.FUZZING)
    assert (report.label, report.related_to_operation, report.info.title) == (SERVER_LABEL, False, "Server Unavailable")
    assert report.info.message == expected_message(operation, list(reversed(cases))[:REPORTED_REQUESTS])


@pytest.mark.parametrize(
    ("sanitization", "credentials"),
    [({}, "[Filtered]"), ({"enabled": False}, "user:secret")],
    ids=["sanitized", "sanitization-disabled"],
)
def test_outage_masks_credentials_in_the_server_address(ctx, sanitization, credentials):
    schema = ctx.openapi.load_schema(
        {"/users": {"get": {}}},
        config=schemathesis.Config.from_dict({"output": {"sanitization": sanitization}}),
    )
    with refusing_url() as url:
        base_url = url.replace("http://", "http://user:secret@")
        schema.config.update(base_url=base_url)
        case = schema["/users"]["GET"].Case()
        monitor = ServerMonitor()
        monitor.track(case, lambda: respond(case), transport_kwargs={})

        assert monitor.check_status(refusal(base_url)) is ServerStatus.DOWN
        assert monitor.outage_error(PhaseName.FUZZING).info.message == (
            f"{url.replace('http://', f'http://{credentials}@')} stopped responding. "
            f"Last request before it went away:\n\n    {case.as_curl_command(headers={}, verify=True)}"
        )


def test_outage_lists_a_request_sent_several_times_once(operation):
    monitor = ServerMonitor()
    first = operation.Case(query={"q": "first"})
    repeated = operation.Case(query={"q": "repeated"})
    for case in (first, repeated, repeated):
        monitor.track(case, lambda case=case: respond(case), transport_kwargs={})

    assert monitor.check_status(refusal(operation.base_url)) is ServerStatus.DOWN
    assert monitor.outage_error(PhaseName.FUZZING).info.message == expected_message(operation, [repeated, first])


def test_outage_leaves_out_a_request_cut_off_by_the_time_limit(operation):
    monitor = ServerMonitor()
    responded = operation.Case(query={"q": "responded"})
    monitor.track(responded, lambda: respond(responded), transport_kwargs={})
    cut_off = operation.Case(query={"q": "cut-off"})
    time_budget = TimeBudget(limit=60)

    def send():
        with time_budget.limit_request(None):
            time_out(cut_off)

    with pytest.raises(BudgetExpired):
        monitor.track(cut_off, send, transport_kwargs={})

    # The run is over even if the clock has not reached the limit yet.
    assert time_budget.is_spent
    assert monitor.check_status(refusal(operation.base_url)) is ServerStatus.DOWN
    assert monitor.outage_error(PhaseName.FUZZING).info.message == expected_message(operation, [responded])


def test_time_limit_does_not_hide_a_refused_connection(operation):
    time_budget = TimeBudget(limit=60)
    with pytest.raises(requests.ConnectionError), time_budget.limit_request(None):
        requests.get(f"{operation.base_url}/users", timeout=1)
    assert not time_budget.is_spent


def test_outage_lists_a_request_that_never_came_back(operation):
    monitor = ServerMonitor()
    responded = operation.Case(query={"q": "responded"})
    monitor.track(responded, lambda: respond(responded), transport_kwargs={})

    hanging = operation.Case(query={"q": "hanging"})
    release = threading.Event()
    worker = hang(monitor, hanging, release)
    try:
        assert monitor.check_status(refusal(operation.base_url)) is ServerStatus.DOWN
        assert monitor.outage_error(PhaseName.FUZZING).info.message == expected_message(operation, [hanging, responded])
    finally:
        release.set()
        worker.join()


def test_workers_left_hanging_by_the_outage_do_not_hide_the_culprit_with_a_response(operation):
    monitor = ServerMonitor()
    culprit = operation.Case(query={"q": "culprit"})
    monitor.track(culprit, lambda: respond(culprit), transport_kwargs={})

    release = threading.Event()
    hanging = [operation.Case(query={"q": f"hanging-{index}"}) for index in range(REPORTED_REQUESTS)]
    workers = [hang(monitor, case, release) for case in hanging]
    try:
        assert monitor.check_status(refusal(operation.base_url)) is ServerStatus.DOWN
        assert monitor.outage_error(PhaseName.FUZZING).info.message == expected_message(
            operation, [hanging[-1], culprit]
        )
    finally:
        release.set()
        for worker in workers:
            worker.join()


def test_first_request_to_time_out_after_the_last_response_leads_the_outage(operation):
    monitor = ServerMonitor()
    slow = operation.Case(query={"q": "slow"})
    with pytest.raises(requests.ReadTimeout):
        monitor.track(slow, lambda: time_out(slow), transport_kwargs={})
    responded = operation.Case(query={"q": "responded"})
    monitor.track(responded, lambda: respond(responded), transport_kwargs={})
    # Requests sent after the culprit hang on the same outage until they time out too.
    timed_out = [operation.Case(query={"q": f"timed-out-{index}"}) for index in range(REPORTED_REQUESTS)]
    for case in timed_out:
        with pytest.raises(requests.ReadTimeout):
            monitor.track(case, lambda case=case: time_out(case), transport_kwargs={})

    assert monitor.check_status(refusal(operation.base_url)) is ServerStatus.DOWN
    info = monitor.outage_error(PhaseName.FUZZING).info
    # The culprit is listed, so no tip points to older requests.
    assert (info.message, info.suggestion()) == (expected_message(operation, [timed_out[0], responded]), None)


def drop(case):
    request = requests.Request("GET", f"{case.operation.base_url}/users").prepare()
    raise requests.ConnectionError(ConnectionResetError("Connection reset by peer"), request=request)


def test_call_dropped_by_the_crash_leads_calls_left_hanging_timed_out_and_dropped_after_it(operation):
    monitor = ServerMonitor()
    responded = operation.Case(query={"q": "responded"})
    monitor.track(responded, lambda: respond(responded), transport_kwargs={})
    timed_out = operation.Case(query={"q": "timed-out"})
    with pytest.raises(requests.ReadTimeout):
        monitor.track(timed_out, lambda: time_out(timed_out), transport_kwargs={})
    hanging = operation.Case(query={"q": "hanging"})
    release = threading.Event()
    worker = hang(monitor, hanging, release)
    crash = operation.Case(query={"q": "crash"})
    later = operation.Case(query={"q": "later"})
    try:
        with pytest.raises(requests.ConnectionError) as exc_info:
            monitor.track(crash, lambda: drop(crash), transport_kwargs={})
        with pytest.raises(requests.ConnectionError):
            monitor.track(later, lambda: drop(later), transport_kwargs={})

        assert monitor.check_status(exc_info.value) is ServerStatus.DOWN
        assert monitor.outage_error(PhaseName.FUZZING).info.message == expected_message(
            operation, [crash, hanging, timed_out, later, responded]
        )
    finally:
        release.set()
        worker.join()


def test_workers_refused_after_the_verdict_reuse_it_instead_of_probing_again(ctx, app_runner):
    # The server is back after the checks behind the first verdict, so one more check would find it.
    operation = operation_behind_proxy(ctx, app_runner, resets=CONFIRMATION_ATTEMPTS)
    monitor = ServerMonitor()
    first = operation.Case(query={"q": "first"})
    monitor.track(first, lambda: respond(first), transport_kwargs={})
    assert monitor.check_status(refusal_before_restart(first)) is ServerStatus.DOWN

    later = operation.Case(query={"q": "later"})
    monitor.track(later, lambda: respond(later), transport_kwargs={})
    assert monitor.check_status(refusal_before_restart(later)) is ServerStatus.DOWN

    assert monitor.outage_error(PhaseName.FUZZING).info.message == expected_message(operation, [first])


@pytest.mark.parametrize(
    ("max_time", "is_interrupted", "expected"),
    [(None, False, ServerStatus.RESTARTED), (0, False, ServerStatus.DOWN), (None, True, ServerStatus.DOWN)],
    ids=["running", "time-limit", "interrupted"],
)
def test_waiting_for_a_restart_ends_with_the_run(ctx, app_runner, monkeypatch, max_time, is_interrupted, expected):
    monkeypatch.setattr("schemathesis.engine.outage.RESTART_TIMEOUT", 10.0)
    # The server is back for the first check after the outage is confirmed.
    operation = operation_behind_proxy(ctx, app_runner, resets=CONFIRMATION_ATTEMPTS)
    control = ExecutionControl(stop_event=threading.Event(), max_failures=None, max_time=max_time)
    monitor = ServerMonitor(control=control)
    case = operation.Case()
    monitor.track(case, lambda: respond(case), transport_kwargs={})
    with pytest.raises(requests.ConnectionError) as crash:
        monitor.track(case, lambda: drop(case), transport_kwargs={})
    if is_interrupted:
        control.stop()

    assert monitor.check_status(crash.value) is expected


def test_only_the_newest_of_requests_cut_off_together_is_blamed_after_a_restart(ctx, app_runner):
    # The second check of the server finds it restarted.
    operation = operation_behind_proxy(ctx, app_runner, resets=1)
    monitor = ServerMonitor()
    responded, slow, crash = (operation.Case(query={"q": name}) for name in ("responded", "slow", "crash"))
    monitor.track(responded, lambda: respond(responded), transport_kwargs={})
    errors = {}

    def cut_off(case, meanwhile=None):
        def send():
            if meanwhile is not None:
                meanwhile()
            drop(case)

        with pytest.raises(requests.ConnectionError) as exc_info:
            monitor.track(case, send, transport_kwargs={})
        errors[case.query["q"]] = exc_info.value

    cut_off(slow, meanwhile=lambda: cut_off(crash))

    statuses = [monitor.check_status(errors[name]) for name in ("slow", "crash")]
    assert statuses == [ServerStatus.RESTARTED, ServerStatus.RESTARTED]
    assert [monitor.is_after_outage(errors[name]) for name in ("slow", "crash")] == [True, False]


def test_port_proxy_without_a_server_behind_it_does_not_look_like_a_restart(ctx, app_runner):
    with refusing_url() as url:
        proxy_port = app_runner.run_port_proxy(int(url.rpartition(":")[2]))
        schema = ctx.openapi.load_schema({"/users": {"get": {}}})
        schema.config.update(base_url=f"http://127.0.0.1:{proxy_port}")
        case = schema["/users"]["get"].Case()
        monitor = ServerMonitor()
        monitor.track(case, lambda: respond(case), transport_kwargs={})
        request = requests.Request("GET", f"{case.operation.base_url}/users").prepare()
        # Refused before the proxy started.
        refused = requests.ConnectionError(ConnectionRefusedError("Connection refused"), request=request)

        assert monitor.check_status(refused) is ServerStatus.DOWN


def test_refusal_from_another_address_is_not_an_outage(operation):
    monitor = ServerMonitor()
    case = operation.Case()
    monitor.track(case, lambda: respond(case), transport_kwargs={})

    assert monitor.check_status(refusal("http://127.0.0.1:2")) is ServerStatus.RESPONDING
    assert monitor.outage_error(PhaseName.FUZZING) is None


def test_requests_to_an_app_are_never_tracked(ctx):
    # An app is called in-process, so it has no host that could start refusing connections.
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})
    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/users"]["GET"]
    monitor = ServerMonitor()
    case = operation.Case()
    monitor.track(case, lambda: respond(case), transport_kwargs={})

    with refusing_url() as other:
        assert monitor.check_status(refusal(other)) is ServerStatus.RESPONDING


def test_refusal_from_a_server_never_reached_is_not_an_outage(operation):
    assert ServerMonitor().check_status(refusal(operation.base_url)) is ServerStatus.RESPONDING


def test_a_request_that_never_reached_the_server_does_not_prove_it_was_up(operation):
    monitor = ServerMonitor()
    case = operation.Case()

    def send():
        raise refusal(operation.base_url)

    with pytest.raises(requests.ConnectionError):
        monitor.track(case, send, transport_kwargs={})

    assert monitor.check_status(refusal(operation.base_url)) is ServerStatus.RESPONDING


def test_tracked_responses_and_timeouts_set_the_operation_timeout(operation):
    health = HealthState()
    monitor = ServerMonitor(health=health)
    case = operation.Case()
    monitor.track(case, lambda: respond(case, elapsed=0.5), transport_kwargs={})
    for _ in range(2):
        with pytest.raises(requests.ReadTimeout):
            monitor.track(case, lambda: time_out(case), transport_kwargs={})

    assert health.timeout_override(operation.label) == 2.0


@pytest.mark.parametrize("proxied", [False, True], ids=["direct", "behind-port-proxy"])
@pytest.mark.parametrize("tls", [False, True], ids=["plaintext", "tls"])
def test_grpc_server_that_stops_is_an_outage(ctx, app_runner, tls, proxied):
    server = ctx.grpc.apps.users(tls=tls)
    target = server.target
    if proxied:
        scheme_and_host, _, port = target.rpartition(":")
        target = f"{scheme_and_host}:{app_runner.run_port_proxy(int(port))}"
    config = {"base-url": target, **({"tls-verify": str(server.ca_path)} if tls else {})}
    case = grpc_operation(server, **config).Case(body={"userId": 7})
    monitor = ServerMonitor()
    monitor.track(case, case.call, transport_kwargs={})
    server.stop()

    with pytest.raises(requests.ConnectionError) as exc_info:
        monitor.track(case, case.call, transport_kwargs={})

    assert monitor.check_status(exc_info.value) is ServerStatus.DOWN
    info = monitor.outage_error(PhaseName.FUZZING).info
    # A cached channel or a port proxy can cut off or reset the call; that call is the culprit, so no tip follows.
    tip = (
        # HAR reports do not record gRPC calls.
        "If the server crashed, the request that caused it may be older than these."
        if is_connection_refused(exc_info.value)
        else None
    )
    assert (info.message, info.suggestion()) == (
        f"{target} stopped responding. Last request before it went away:\n\n"
        f"    {case.as_reproduction_command(headers={}, verify=True)}",
        tip,
    )


def grpc_operation(server, **config):
    return load(server, **config)["pkg.Users"]["GetUser"]


def responded_then_crash(ctx, how="exit"):
    server = ctx.grpc.apps.crashing_users(how)
    operation = grpc_operation(server)
    responded = operation.Case(body={"userId": 7})
    crash = operation.Case(body={"userId": 500})
    monitor = ServerMonitor()
    monitor.track(responded, responded.call, transport_kwargs={})
    return server, operation, monitor, responded, crash


def grpc_message(server, cases):
    commands = "\n\n".join(f"    {case.as_reproduction_command(headers={}, verify=True)}" for case in cases)
    return f"{server.target} stopped responding. Last requests before it went away:\n\n{commands}"


# The culprit is listed, so no tip points to older requests.
@pytest.mark.parametrize("how", ["exit", "stop"], ids=["connection-dropped", "calls-cancelled"])
def test_grpc_call_that_crashes_the_server_is_listed_in_the_outage(ctx, how):
    server, _, monitor, responded, crash = responded_then_crash(ctx, how)

    with pytest.raises(requests.ConnectionError) as exc_info:
        monitor.track(crash, crash.call, transport_kwargs={})

    assert monitor.check_status(exc_info.value) is ServerStatus.DOWN
    info = monitor.outage_error(PhaseName.FUZZING).info
    assert (info.message, info.suggestion()) == (grpc_message(server, [crash, responded]), None)


def test_grpc_call_that_timed_out_before_the_crash_is_listed_after_the_call_it_dropped(ctx):
    server, operation, monitor, responded, crash = responded_then_crash(ctx)
    slow = operation.Case(body={"userId": 13})
    with pytest.raises(requests.ReadTimeout):
        monitor.track(slow, lambda: slow.call(timeout=0.2), transport_kwargs={})

    with pytest.raises(requests.ConnectionError) as exc_info:
        monitor.track(crash, crash.call, transport_kwargs={})

    assert monitor.check_status(exc_info.value) is ServerStatus.DOWN
    assert monitor.is_after_outage(exc_info.value) is False
    assert monitor.outage_error(PhaseName.FUZZING).info.message == grpc_message(server, [crash, slow, responded])


# The call only cut off by the crash confirms the outage first, yet the culprit alone is an error of its own.
def test_grpc_calls_dropped_together_by_a_crash_list_the_latest_first_and_only_it_as_an_operation_error(ctx):
    server, operation, monitor, responded, crash = responded_then_crash(ctx)
    slow = operation.Case(body={"userId": 13})
    slow_errors = []

    def call_slow():
        with pytest.raises(requests.ConnectionError) as slow_info:
            monitor.track(slow, slow.call, transport_kwargs={})
        slow_errors.append(slow_info.value)

    worker = threading.Thread(target=call_slow)
    worker.start()
    server.wait_for_call(13)
    with pytest.raises(requests.ConnectionError) as exc_info:
        monitor.track(crash, crash.call, transport_kwargs={})
    worker.join()

    assert monitor.check_status(slow_errors[0]) is ServerStatus.DOWN
    assert monitor.check_status(exc_info.value) is ServerStatus.DOWN
    assert (monitor.is_after_outage(slow_errors[0]), monitor.is_after_outage(exc_info.value)) == (True, False)
    assert monitor.outage_error(PhaseName.FUZZING).info.message == grpc_message(server, [crash, slow, responded])


@pytest.mark.parametrize("tls", [False, True], ids=["plaintext", "tls"])
def test_live_grpc_server_after_a_dropped_call_is_not_an_outage(ctx, tls):
    server = ctx.grpc.apps.users(tls=tls)
    operation = grpc_operation(server, **({"tls-verify": str(server.ca_path)} if tls else {}))
    case = operation.Case(body={"userId": 7})
    monitor = ServerMonitor()
    monitor.track(case, case.call, transport_kwargs={})
    request = requests.Request("POST", f"{server.target}{operation.path}").prepare()
    dropped = requests.ConnectionError(ConnectionAbortedError("Connection aborted. Socket closed"), request=request)

    assert monitor.check_status(dropped) is ServerStatus.RESPONDING


@pytest.mark.parametrize(
    ("variable", "status"),
    [("ALL_PROXY", ServerStatus.DOWN), ("grpc_proxy", ServerStatus.RESPONDING)],
    ids=["ignored-by-grpc", "used-by-grpc"],
)
def test_grpc_outage_follows_grpc_proxy_variables(ctx, monkeypatch, variable, status):
    _, _, monitor, _, crash = responded_then_crash(ctx)
    monkeypatch.setenv(variable, "http://127.0.0.1:1")

    with pytest.raises(requests.ConnectionError) as exc_info:
        monitor.track(crash, crash.call, transport_kwargs={})

    assert monitor.check_status(exc_info.value) is status
