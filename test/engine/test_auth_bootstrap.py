import flask
import pytest
from flask import jsonify

import schemathesis
from schemathesis.config import HttpBearerAuthConfig
from schemathesis.engine import Status, events
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from test.utils import EventStream


def _run(schema, **kwargs):
    return EventStream(schema, phases=[PhaseName.FUZZING], max_examples=5, **kwargs).execute()


def _auth_payload(stream):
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
        "bootstrap": (_auth_payload(stream).status, _auth_payload(stream).failure_stage),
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


_ACCOUNT = {
    "type": "object",
    "properties": {
        "username": {"type": "string"},
        "password": {"type": "string"},
        "role": {"type": "string", "enum": ["USER", "ADMIN"]},
    },
    "required": ["username", "password", "role"],
}
_ACCOUNT_REFERENCE = {"$ref": "#/components/schemas/Account"}


@pytest.mark.parametrize(
    ("version", "body", "components"),
    [
        ("3.0.2", _ACCOUNT, {}),
        ("3.0.2", _ACCOUNT_REFERENCE, {"Account": {"$ref": "#/components/schemas/User"}, "User": _ACCOUNT}),
        ("3.0.2", {**_ACCOUNT, "nullable": True}, {}),
        ("3.0.2", _ACCOUNT_REFERENCE, {"Account": {**_ACCOUNT, "nullable": True}}),
        (
            "3.0.2",
            {
                **_ACCOUNT,
                "properties": {**_ACCOUNT["properties"], "password": {"$ref": "#/components/schemas/Password"}},
                "nullable": True,
            },
            {"Password": {"type": "string"}},
        ),
        (
            "3.1.0",
            _ACCOUNT_REFERENCE,
            {
                "Account": {
                    **_ACCOUNT,
                    "properties": {
                        "username": {"type": "string"},
                        "password": {"$ref": "#/components/schemas/Password"},
                        "role": {"$ref": "#/components/schemas/Role"},
                    },
                },
                "Password": {"type": "string"},
                "Role": {"type": "string", "enum": ["USER", "ADMIN"]},
            },
        ),
        (
            "3.1.0",
            {
                **_ACCOUNT,
                "properties": {
                    **_ACCOUNT["properties"],
                    "nickname": {"$ref": "#/components/schemas/Nickname", "minLength": 3},
                },
            },
            {"Nickname": {"type": "string"}},
        ),
        (
            "3.1.0",
            {
                **_ACCOUNT,
                "properties": {
                    **_ACCOUNT["properties"],
                    "role": {"$ref": "#/components/schemas/Role", "default": "USER"},
                },
            },
            {"Role": {"type": "string", "enum": ["USER", "ADMIN"]}},
        ),
        ("3.0.2", {**_ACCOUNT, "required": ["username", "password", "role", "role"]}, {}),
    ],
    ids=[
        "inline",
        "reference-to-reference",
        "nullable",
        "nullable-reference",
        "nullable-with-field-reference",
        "field-references",
        "keyword-beside-field-reference",
        "default-beside-role-reference",
        "repeated-required-name",
    ],
)
def test_sign_up_reads_credentials_from_every_schema_form(ctx, app_runner, version, body, components):
    content = {"requestBody": {"content": {"application/json": {"schema": body}}}}
    token = {"type": "object", "properties": {"token": {"type": "string"}}}
    app = ctx.openapi.make_flask_app(
        {
            "/register": {"post": {**content, "responses": {"201": {"description": "Created"}}}},
            "/login": {
                "post": {
                    **content,
                    "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": token}}}},
                }
            },
            "/orders": {"get": {"security": [{"bearerAuth": []}], "responses": {"200": {"description": "OK"}}}},
        },
        version=version,
        components={"schemas": components, "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
    )
    accounts = {}

    @app.post("/register")
    def register():
        account = flask.request.get_json(silent=True)
        if (
            not isinstance(account, dict)
            or not isinstance(account.get("username"), str)
            or len(account.get("nickname", "abc")) < 3
        ):
            return jsonify({}), 400
        accounts[account["username"]] = account
        return jsonify({}), 201

    @app.post("/login")
    def login():
        credentials = flask.request.get_json(silent=True)
        account = accounts.get(str(credentials.get("username"))) if isinstance(credentials, dict) else None
        if account is None or account.get("password") != credentials.get("password") or account.get("role") != "ADMIN":
            return jsonify({}), 401
        return jsonify({"token": "secret-token"})

    @app.get("/orders")
    def orders():
        authenticated = flask.request.headers.get("Authorization") == "Bearer secret-token"
        return jsonify([]), 200 if authenticated else 401

    stream = _run(schemathesis.openapi.from_url(app_runner.openapi_url(app)), modes=[GenerationMode.POSITIVE])
    assert (_auth_payload(stream).status, set(_statuses(stream, "GET /orders"))) == (Status.SUCCESS, {200})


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
    assert (_auth_payload(stream).status, stream.find_all(events.ScenarioStarted, phase=PhaseName.SETUP)) == (
        Status.SKIP,
        [],
    )


def test_no_flow_is_a_silent_success(ctx):
    api = ctx.openapi.apps.success()
    payload = _auth_payload(_run(schemathesis.openapi.from_url(api.schema_url)))
    assert (payload.status, payload.spec) == (Status.SUCCESS, None)


def test_unreachable_sign_up_is_a_register_failure(ctx, app_runner):
    api = ctx.openapi.apps.sign_up_and_login()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(base_url=f"http://127.0.0.1:{app_runner.run_resetting_server()}")
    payload = _auth_payload(_run(schema))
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
