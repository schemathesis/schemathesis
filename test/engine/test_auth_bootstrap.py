import pytest

import schemathesis
from schemathesis.config import HttpBearerAuthConfig
from schemathesis.engine import Status, events
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from test.utils import EventStream


def _run(schema, **kwargs):
    return EventStream(schema, phases=[PhaseName.FUZZING], max_examples=5, **kwargs).execute()


def _bootstrap(stream):
    return stream.find(events.PhaseFinished, phase=lambda phase: phase.name is PhaseName.SETUP).payload.auth


def _statuses(stream, label):
    return [
        interaction.response.status_code
        for event in stream.find_all(events.ScenarioFinished, label=label)
        if event.phase is not PhaseName.SETUP
        for interaction in event.recorder.interactions.values()
    ]


@pytest.mark.parametrize("transport", ["http", "wsgi"])
def test_sign_up_and_login_authenticate_protected_operations(ctx, transport):
    api = ctx.openapi.apps.sign_up_and_login()
    if transport == "http":
        schema = schemathesis.openapi.from_url(api.schema_url)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app)
    stream = _run(schema)
    sign_up = next(request.json() for request in api.requests if request.path == "/auth/register")
    assert {
        "bootstrap": (_bootstrap(stream).status, _bootstrap(stream).failure_stage),
        "scenarios": [
            (
                event.label,
                event.status,
                [interaction.response.status_code for interaction in event.recorder.interactions.values()],
            )
            for event in stream.find_all(events.ScenarioFinished, phase=PhaseName.SETUP)
        ],
        "sign_up": (sorted(sign_up), bool(sign_up["firstName"].strip())),
        "orders_authenticated": 200 in _statuses(stream, "GET /orders"),
    } == {
        "bootstrap": (Status.SUCCESS, None),
        "scenarios": [
            ("POST /auth/register", Status.SUCCESS, [201]),
            ("POST /auth/login", Status.SUCCESS, [200]),
        ],
        "sign_up": (["email", "firstName", "password", "role", "username"], True),
        "orders_authenticated": True,
    }


def test_fuzzed_login_reuses_signed_up_credentials(ctx):
    api = ctx.openapi.apps.sign_up_and_login()
    stream = _run(schemathesis.openapi.from_url(api.schema_url), modes=[GenerationMode.POSITIVE], seed=1)
    assert 200 in _statuses(stream, "POST /auth/login")


# Operations an ordinary account may not touch open up only to the most privileged role the sign-up offers.
def test_sign_up_registers_the_most_privileged_role(ctx):
    api = ctx.openapi.apps.sign_up_and_login("admin-only")
    stream = _run(schemathesis.openapi.from_url(api.schema_url))
    sign_up = next(request.json() for request in api.requests if request.path == "/auth/register")
    assert (sign_up["role"], 200 in _statuses(stream, "GET /orders")) == ("ADMIN", True)


def test_sign_up_keeps_generated_role_when_no_privileged_role_is_offered(ctx):
    api = ctx.openapi.apps.sign_up_and_login("ordinary-role")
    _run(schemathesis.openapi.from_url(api.schema_url))
    sign_up = next(request.json() for request in api.requests if request.path == "/auth/register")
    assert sign_up["role"] == "MEMBER"


def _configure_scheme(schema):
    schema.config.auth.openapi.schemes["bearerAuth"] = HttpBearerAuthConfig(bearer="token-0")
    return {}


def _programmatic_auth(schema):
    @schema.auth()
    class Auth:
        def get(self, case, context):
            return "token-0"

        def set(self, case, data, context):
            case.headers = {"Authorization": f"Bearer {data}"}

    return {}


@pytest.mark.parametrize(
    "provide",
    [_configure_scheme, _programmatic_auth, lambda schema: {"headers": {"Authorization": "Bearer token-0"}}],
    ids=["openapi-scheme", "programmatic", "header"],
)
def test_bootstrap_skipped_when_auth_is_provided(ctx, provide):
    api = ctx.openapi.apps.sign_up_and_login()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = _run(schema, **provide(schema))
    assert (_bootstrap(stream).status, stream.find_all(events.ScenarioStarted, phase=PhaseName.SETUP)) == (
        Status.SKIP,
        [],
    )


def test_no_flow_is_a_silent_success(ctx):
    api = ctx.openapi.apps.success()
    payload = _bootstrap(_run(schemathesis.openapi.from_url(api.schema_url)))
    assert (payload.status, payload.spec) == (Status.SUCCESS, None)


def test_unreachable_sign_up_is_a_register_failure(ctx, app_runner):
    api = ctx.openapi.apps.sign_up_and_login()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(base_url=f"http://127.0.0.1:{app_runner.run_resetting_server()}")
    payload = _bootstrap(_run(schema))
    assert (payload.status, payload.failure_stage, payload.status_code) == (Status.ERROR, "register", None)


@pytest.mark.parametrize("behavior", ["logout", "delete-account"])
def test_signed_up_session_recovers_after_a_test_ends_it(ctx, behavior):
    api = ctx.openapi.apps.sign_up_and_login(behavior)
    stream = _run(schemathesis.openapi.from_url(api.schema_url), modes=[GenerationMode.POSITIVE])
    summary = stream.find(events.EngineFinished).payload
    assert {
        "reauth": (summary.reauth_count > 0, summary.reauth_broke),
        "orders": set(_statuses(stream, "GET /orders")),
    } == {"reauth": (True, False), "orders": {200}}


def test_signed_up_session_needs_no_login_beyond_setup(ctx):
    api = ctx.openapi.apps.sign_up_and_login()
    _run(schemathesis.openapi.from_url(api.schema_url))
    # Token refreshes are sent without the User-Agent that test cases send.
    assert [
        request.headers.get("User-Agent")
        for request in api.requests
        if request.path == "/auth/login" and not request.headers.get("User-Agent", "").startswith("schemathesis")
    ] == []
