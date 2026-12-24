from concurrent.futures import ThreadPoolExecutor

import pytest
from flask import jsonify, request

import schemathesis
from schemathesis.auths import (
    GLOBAL_AUTH_STORAGE,
    TOKEN_FETCH_BREAKER_THRESHOLD,
    AuthContext,
    CachingAuthProvider,
    KeyedCachingAuthProvider,
)
from schemathesis.core.errors import AuthenticationError
from schemathesis.specs.openapi.auths import DynamicTokenAuthProvider, HttpBearerAuthProvider


def _dynamic_provider(inner_cls):
    return CachingAuthProvider(
        inner_cls(
            path="/api/fail",
            method="post",
            payload=None,
            extract_from="body",
            extract_selector="/access_token",
            _applier=HttpBearerAuthProvider(bearer=""),
        ),
        refresh_interval=10_000,
    )


def test_repeated_fetch_failures_stop_hammering_login(auth_operation):
    attempts = {"n": 0}

    class AlwaysLocked(DynamicTokenAuthProvider):
        def get(self, case, ctx):
            attempts["n"] += 1
            raise AuthenticationError("AlwaysLocked", "get", "account locked")

    provider = _dynamic_provider(AlwaysLocked)
    ctx = AuthContext(operation=auth_operation, app=None)
    case = auth_operation.Case()
    for _ in range(50):
        with pytest.raises(AuthenticationError):
            provider.get(case, ctx)
    assert attempts["n"] == TOKEN_FETCH_BREAKER_THRESHOLD


# Replays of one run hit the breaker at different moments; each must report the same failure.
def test_fetch_breaker_message_does_not_change_during_cooldown(auth_operation):
    clock = {"value": 0.0}

    class AlwaysLocked(DynamicTokenAuthProvider):
        def get(self, case, ctx):
            raise AuthenticationError("AlwaysLocked", "get", "account locked")

    provider = _dynamic_provider(AlwaysLocked)
    provider.timer = lambda: clock["value"]
    ctx = AuthContext(operation=auth_operation, app=None)
    case = auth_operation.Case()
    for _ in range(TOKEN_FETCH_BREAKER_THRESHOLD):
        with pytest.raises(AuthenticationError):
            provider.get(case, ctx)
    messages = []
    for elapsed in (0.4, 0.6, 12.0):
        clock["value"] = elapsed
        with pytest.raises(AuthenticationError) as exc:
            provider.get(case, ctx)
        messages.append(exc.value.message)
    assert (
        messages
        == ["Token fetch failed 3 times in a row; retrying after a 30s cooldown\n\nLast error: account locked"] * 3
    )


def test_successful_fetch_resets_failure_counter(auth_operation):
    attempts = {"n": 0}
    schedule = [False, False, True, False, False, False]

    class Flaky(DynamicTokenAuthProvider):
        def get(self, case, ctx):
            ok = schedule[attempts["n"]]
            attempts["n"] += 1
            if ok:
                return "token"
            raise AuthenticationError("Flaky", "get", "transient blip")

    provider = _dynamic_provider(Flaky)
    ctx = AuthContext(operation=auth_operation, app=None)
    case = auth_operation.Case()
    for _ in range(2):
        with pytest.raises(AuthenticationError):
            provider.get(case, ctx)
    for _ in range(4):
        provider.invalidate()
        assert provider.get(case, ctx) == "token"
    assert attempts["n"] == len(schedule)


def _login_provider(clock):
    return CachingAuthProvider(
        DynamicTokenAuthProvider(
            path="/api/login",
            method="post",
            payload=None,
            extract_from="body",
            extract_selector="/access_token",
            _applier=HttpBearerAuthProvider(bearer=""),
        ),
        refresh_interval=10_000,
        timer=lambda: clock["value"],
    )


def test_fetch_breaker_retries_once_the_endpoint_recovers(ctx):
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})
    attempts = {"n": 0}
    clock = {"value": 0.0}

    @app.route("/api/login", methods=["POST"])
    def login():
        attempts["n"] += 1
        if attempts["n"] <= TOKEN_FETCH_BREAKER_THRESHOLD:
            return jsonify({"error": "starting up"}), 503
        return jsonify({"access_token": "test-token"})

    operation = ctx.openapi.load_app_schema(app)["/data"]["GET"]
    provider = _login_provider(clock)
    context = AuthContext(operation=operation, app=None)
    case = operation.Case()
    for _ in range(TOKEN_FETCH_BREAKER_THRESHOLD + 2):
        with pytest.raises(AuthenticationError):
            provider.get(case, context)
    assert attempts["n"] == TOKEN_FETCH_BREAKER_THRESHOLD

    # Any wait longer than the breaker's cooldown must let the next fetch through.
    clock["value"] += 3600
    assert provider.get(case, context) == "test-token"


def test_fetch_breaker_probes_at_most_once_per_cooldown(ctx):
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})
    attempts = {"n": 0}
    clock = {"value": 0.0}

    @app.route("/api/login", methods=["POST"])
    def login():
        attempts["n"] += 1
        return jsonify({"error": "down"}), 503

    operation = ctx.openapi.load_app_schema(app)["/data"]["GET"]
    provider = _login_provider(clock)
    context = AuthContext(operation=operation, app=None)
    case = operation.Case()
    for _ in range(TOKEN_FETCH_BREAKER_THRESHOLD):
        with pytest.raises(AuthenticationError):
            provider.get(case, context)
    for _ in range(3):
        clock["value"] += 3600
        for _ in range(5):
            with pytest.raises(AuthenticationError):
                provider.get(case, context)
    assert attempts["n"] == TOKEN_FETCH_BREAKER_THRESHOLD + 3


# A test that changes the login password does not end the session the API already issued.
def test_failed_scheduled_refresh_keeps_last_credentials(ctx):
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})
    logins = {"n": 0}
    clock = {"value": 0.0}

    @app.route("/api/login", methods=["POST"])
    def login():
        logins["n"] += 1
        if logins["n"] == 1:
            return jsonify({"access_token": "test-token"})
        return jsonify({"error": "invalid credentials"}), 401

    @app.route("/data")
    def data():
        if request.headers.get("Authorization") == "Bearer test-token":
            return jsonify({"result": "ok"})
        return jsonify({"error": "unauthorized"}), 401

    operation = ctx.openapi.load_app_schema(app)["/data"]["GET"]
    provider = _login_provider(clock)
    context = AuthContext(operation=operation, app=None)
    provider.get(operation.Case(), context)
    clock["value"] += 10_000
    sent = []
    for _ in range(TOKEN_FETCH_BREAKER_THRESHOLD + 2):
        case = operation.Case()
        provider.set(case, provider.get(case, context), context)
        sent.append((case.headers["Authorization"], case.call().status_code))
    assert sent == [("Bearer test-token", 200)] * (TOKEN_FETCH_BREAKER_THRESHOLD + 2)
    assert logins["n"] == 1 + TOKEN_FETCH_BREAKER_THRESHOLD


def test_keyed_breaker_is_per_key(auth_operation):
    attempts = {"admin": 0, "user": 0}
    scope = {"value": "admin"}

    class PerScope(DynamicTokenAuthProvider):
        def get(self, case, ctx):
            current = scope["value"]
            attempts[current] += 1
            if current == "admin":
                raise AuthenticationError("PerScope", "get", "admin locked")
            return "user-token"

    provider = KeyedCachingAuthProvider(
        PerScope(
            path="/api/fail",
            method="post",
            payload=None,
            extract_from="body",
            extract_selector="/access_token",
            _applier=HttpBearerAuthProvider(bearer=""),
        ),
        refresh_interval=10_000,
        cache_by_key=lambda case, ctx: scope["value"],
    )
    ctx = AuthContext(operation=auth_operation, app=None)
    case = auth_operation.Case()
    for _ in range(TOKEN_FETCH_BREAKER_THRESHOLD + 2):
        with pytest.raises(AuthenticationError):
            provider.get(case, ctx)

    scope["value"] = "user"
    assert provider.get(case, ctx) == "user-token"
    assert attempts["user"] == 1


def test_invalidate_forces_refetch(auth_operation):
    calls = {"n": 0}

    class Counting(DynamicTokenAuthProvider):
        def get(self, case, ctx):
            calls["n"] += 1
            return "t"

    provider = CachingAuthProvider(
        Counting(
            path="/api/body-auth",
            method="post",
            payload=None,
            extract_from="body",
            extract_selector="/access_token",
            _applier=HttpBearerAuthProvider(bearer=""),
        ),
        refresh_interval=10_000,
    )
    ctx = AuthContext(operation=auth_operation, app=None)
    case = auth_operation.Case()
    provider.get(case, ctx)
    provider.get(case, ctx)
    assert calls["n"] == 1
    provider.invalidate()
    provider.get(case, ctx)
    assert calls["n"] == 2


def test_keyed_invalidate_while_another_worker_logs_in(auth_operation):
    scope = {"value": 0}

    class PerScope:
        def get(self, case, ctx):
            return f"token-{scope['value']}"

    provider = KeyedCachingAuthProvider(PerScope(), cache_by_key=lambda case, ctx: scope["value"])
    ctx = AuthContext(operation=auth_operation, app=None)
    case = auth_operation.Case()

    def log_in():
        for value in range(20_000):
            scope["value"] = value
            provider.get(case, ctx)

    with ThreadPoolExecutor(max_workers=1) as executor:
        logins = executor.submit(log_in)
        while not logins.done():
            provider.invalidate()
    logins.result()


@pytest.mark.parametrize(
    "kwargs, expected",
    [({"retry_on": [401, 440]}, [401, 440]), ({"retry_on": []}, [])],
    ids=["explicit", "empty-disables"],
)
def test_auth_decorator_retry_on(kwargs, expected):

    @schemathesis.auth(**kwargs)
    class TokenAuth:
        def get(self, case, ctx):
            return "t"

        def set(self, case, data, ctx):
            case.headers["Authorization"] = f"Bearer {data}"

    assert GLOBAL_AUTH_STORAGE.providers[-1].retry_on == expected
