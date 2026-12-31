import threading

import pytest
from flask import jsonify, request

import schemathesis
from schemathesis.config._auth import AuthConfig
from schemathesis.core.error_feedback import (
    ErrorFeedbackStore,
    Observation,
    ObservationKind,
    RequiresAuthPayload,
)
from schemathesis.core.parameters import ParameterLocation
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.engine.run import PhaseName
from schemathesis.specs.openapi.auth_inference import record_auth_inference
from test.apps.catalog.openapi.modifiers.stateful import RequireBearerAuth
from test.apps.catalog.openapi.modifiers.under_declared_security import (
    DeclareSecurity,
    DocumentResponseStatus,
    RespondWithStatus,
)
from test.utils import EventStream, refusing_url

VALID_TOKEN = "real-token"


def _load_schema_with_creds(schema_url, *, token=VALID_TOKEN):
    schema = schemathesis.openapi.from_url(schema_url)
    schema.config.auth = AuthConfig.from_dict({"openapi": {"BearerAuth": {"bearer": token}}})
    return schema


def _load_over_network(api):
    return _load_schema_with_creds(api.schema_url)


def _load_wsgi(api):
    schema = schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app)
    schema.config.auth = AuthConfig.from_dict({"openapi": {"BearerAuth": {"bearer": VALID_TOKEN}}})
    return schema


def _make_auth_observation(operation_label: str = "POST /users") -> Observation:
    return Observation(
        operation_label=operation_label,
        location=ParameterLocation.PATH,
        parameter_path=(),
        kind=ObservationKind.REQUIRES_AUTHENTICATION,
        raw_message="401 fixed by BearerAuth",
        payload=RequiresAuthPayload(scheme_name="BearerAuth"),
    )


def _rejected_case(schema):
    operation = next(result.ok() for result in schema.get_all_operations())
    case = operation.Case(method="GET")
    response = case.call()
    assert response.status_code == 401
    return case, response


def _infer_auth(case, response):
    store = ErrorFeedbackStore()
    record_auth_inference(
        store=store,
        recorder=ScenarioRecorder(label="auth-inference-test"),
        case=case,
        response=response,
        transport_kwargs={},
    )
    return store.observations(operation_label=case.operation.label, location=ParameterLocation.PATH)


def test_requires_authentication_kind_round_trips_through_store():
    store = ErrorFeedbackStore()
    observation = _make_auth_observation()
    store.record(observation)
    stored = store.observations(
        operation_label="POST /users",
        location=ParameterLocation.PATH,
    )
    assert stored == (observation,)


def test_record_auth_inference_records_observation_and_mutates_operation(ctx):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_schema_with_creds(api.schema_url)
    case, response_401 = _rejected_case(schema)
    operation = case.operation

    store = ErrorFeedbackStore()
    recorder = ScenarioRecorder(label="auth-inference-test")
    recorder.record_case(parent_id=None, case=case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=case.id, response=response_401)

    record_auth_inference(
        store=store,
        recorder=recorder,
        case=case,
        response=response_401,
        transport_kwargs={},
    )

    observations = store.observations(
        operation_label=operation.label,
        location=ParameterLocation.PATH,
    )
    assert observations == (_make_auth_observation(operation.label),)
    assert operation.schema._inferred_security[operation.label] == [{"BearerAuth": []}]
    assert "security" not in operation.definition.raw


def test_record_auth_inference_skips_non_auth_status_codes(ctx, response_factory):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_schema_with_creds(api.schema_url)
    operation = next(result.ok() for result in schema.get_all_operations())
    case = operation.Case(method="GET")
    response_200 = response_factory.requests(status_code=200)

    assert _infer_auth(case, response_200) == ()
    assert "security" not in operation.definition.raw


def test_record_auth_inference_skips_when_operation_declares_security(ctx):
    api = ctx.openapi.apps.under_declared_security(DeclareSecurity())
    schema = _load_schema_with_creds(api.schema_url)
    case, response_401 = _rejected_case(schema)
    operation = case.operation
    original_security = list(operation.definition.raw.get("security", []))

    assert _infer_auth(case, response_401) == ()
    assert operation.definition.raw.get("security", []) == original_security
    assert operation.label not in operation.schema._inferred_security


def test_record_auth_inference_idempotent_per_operation(ctx):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_schema_with_creds(api.schema_url)
    case, response_401 = _rejected_case(schema)
    operation = case.operation

    store = ErrorFeedbackStore()
    recorder = ScenarioRecorder(label="auth-inference-test")

    for _ in range(2):
        record_auth_inference(
            store=store,
            recorder=recorder,
            case=operation.Case(method="GET"),
            response=response_401,
            transport_kwargs={},
        )

    observations = store.observations(
        operation_label=operation.label,
        location=ParameterLocation.PATH,
    )
    assert observations == (_make_auth_observation(operation.label),)
    assert operation.schema._inferred_security[operation.label] == [{"BearerAuth": []}]
    assert "security" not in operation.definition.raw


def test_record_auth_inference_no_configured_schemes_skips(ctx):
    api = ctx.openapi.apps.under_declared_security()
    schema = schemathesis.openapi.from_url(api.schema_url)
    case, response_401 = _rejected_case(schema)

    assert _infer_auth(case, response_401) == ()


def test_record_auth_inference_retry_still_401_does_not_record(ctx):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_schema_with_creds(api.schema_url, token="WRONG-token")
    case, response_401 = _rejected_case(schema)

    assert _infer_auth(case, response_401) == ()


@pytest.mark.parametrize("load", [_load_over_network, _load_wsgi], ids=["network", "wsgi"])
def test_engine_run_attaches_token_after_inference(ctx, load):
    api = ctx.openapi.apps.under_declared_security()
    schema = load(api)

    for _ in schemathesis.engine.from_schema(schema).execute():
        pass

    token = f"Bearer {VALID_TOKEN}"
    credentials = [request.headers.get("Authorization") for request in api.requests if request.path == "/protected"]
    # The first request with the token is the retry that confirms it; every request after it needs the token too.
    after_inference = credentials[credentials.index(token) + 1 :]
    assert after_inference
    assert set(after_inference) == {token}, credentials


def test_rejected_response_is_checked_when_max_time_cuts_the_retry_with_credentials(ctx, cli, snapshot_cli, run_clock):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"responses": {"200": {"description": "OK"}}}}},
        components={"securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}}},
    )
    release = threading.Event()

    @app.route("/items")
    def items():
        if request.headers.get("Authorization") == f"Bearer {VALID_TOKEN}":
            release.wait(timeout=5)
            run_clock.advance_to(2)
        return jsonify({}), 401

    try:
        result = cli.run_openapi_app(
            app,
            "--phases=fuzzing",
            "--max-time=2",
            "--request-timeout=30",
            "--checks=status_code_conformance",
            config={"auth": {"openapi": {"BearerAuth": {"bearer": VALID_TOKEN}}}},
        )
    finally:
        release.set()
    assert result == snapshot_cli


def test_engine_run_adds_inferred_key_to_query_string_set_by_hook(ctx):
    examples = {"first": {"value": 1}, "second": {"value": 2}}
    page = {**ctx.openapi.parameter("query", "page", {"type": "integer"}), "examples": examples}
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [page]}}},
        components={"securitySchemes": {"Key": {"type": "apiKey", "in": "query", "name": "key"}}},
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append(request.query_string.decode())
        return jsonify({}), 200 if request.args.get("key") == "valid" else 401

    config = schemathesis.Config.from_dict({"auth": {"openapi": {"Key": {"api_key": "valid"}}}})
    schema = ctx.openapi.load_app_schema(app, config=config)

    @schema.hook
    def map_case(context, case):
        case.query = f"page={case.query['page']}"
        return case

    stream = EventStream(schema, phases=[PhaseName.EXAMPLES]).execute()

    stream.assert_no_errors()

    # Cases generated before the first response get the key too.
    assert sent == ["page=1", "page=1&key=valid", "page=2&key=valid"]


def test_engine_run_keeps_hook_authorization_header_after_inference(ctx):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_schema_with_creds(api.schema_url)

    @schema.hook
    def map_case(context, case):
        case.headers["Authorization"] = "Bearer user-token"
        return case

    for _ in schemathesis.engine.from_schema(schema).execute():
        pass

    token = f"Bearer {VALID_TOKEN}"
    credentials = [request.headers.get("Authorization") for request in api.requests if request.path == "/protected"]
    # Only the retry that confirms the inferred scheme sends the configured credentials.
    assert credentials.count(token) == 1
    assert set(credentials) - {token} == {"Bearer user-token"}, credentials


def test_record_auth_inference_skips_when_retry_returns_5xx(ctx):
    api = ctx.openapi.apps.under_declared_security(RespondWithStatus(500))
    schema = _load_schema_with_creds(api.schema_url)
    case, response_401 = _rejected_case(schema)

    assert _infer_auth(case, response_401) == ()


def test_stateful_phase_attaches_token_after_inference(ctx):
    api = ctx.openapi.apps.stateful_users(RequireBearerAuth())
    schema = _load_schema_with_creds(api.schema_url)
    schema.config.phases.examples.enabled = False
    schema.config.phases.coverage.enabled = False
    schema.config.phases.fuzzing.enabled = False
    schema.config.generation.update(max_examples=5)

    for _ in schemathesis.engine.from_schema(schema).execute():
        pass

    credentials = [request.headers.get("Authorization") for request in api.requests]
    # An operation goes out without credentials only until a rejection is retried with them.
    assert credentials.count(f"Bearer {VALID_TOKEN}") > credentials.count(None), credentials


def test_send_with_scheme_forwards_wsgi_app_to_retry(ctx):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_wsgi(api)
    case, response_401 = _rejected_case(schema)
    operation = case.operation

    _infer_auth(case, response_401)

    assert operation.schema._inferred_security[operation.label] == [{"BearerAuth": []}]
    assert "security" not in operation.definition.raw


def test_record_auth_inference_skips_for_non_openapi_schema(ctx, response_factory):
    schema = schemathesis.graphql.from_url(ctx.graphql.apps.books().schema_url)
    operation = schema["Query"]["getBooks"]
    case = operation.Case(body="{ getBooks { id } }")
    response_401 = response_factory.requests(status_code=401)

    assert _infer_auth(case, response_401) == ()


def test_record_auth_inference_skips_on_retry_network_error(ctx, response_factory):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_schema_with_creds(api.schema_url)
    operation = next(result.ok() for result in schema.get_all_operations())
    response_401 = response_factory.requests(status_code=401)

    with refusing_url() as url:
        operation.base_url = url
        observations = _infer_auth(operation.Case(method="GET"), response_401)

    assert observations == ()
    assert "security" not in operation.definition.raw
    assert operation.label not in operation.schema._inferred_security


def test_record_auth_inference_skips_when_provider_raises(ctx, response_factory):
    api = ctx.openapi.apps.under_declared_security()
    schema = _load_schema_with_creds(api.schema_url)
    operation = next(result.ok() for result in schema.get_all_operations())
    case = operation.Case(method="GET")
    response_401 = response_factory.requests(status_code=401)

    schema.config.auth = AuthConfig.from_dict({"openapi": {"BearerAuth": {"api_key": "secret"}}})

    assert _infer_auth(case, response_401) == ()
    assert operation.label not in operation.schema._inferred_security


def test_record_auth_inference_skips_when_retry_returns_undocumented_status(ctx):
    api = ctx.openapi.apps.under_declared_security(RespondWithStatus(404))
    schema = _load_schema_with_creds(api.schema_url)
    case, response_401 = _rejected_case(schema)
    operation = case.operation

    assert _infer_auth(case, response_401) == ()
    assert operation.label not in operation.schema._inferred_security


def test_record_auth_inference_records_documented_4xx_as_auth_success(ctx):
    api = ctx.openapi.apps.under_declared_security(
        RespondWithStatus(422),
        DocumentResponseStatus(422),
    )
    schema = _load_schema_with_creds(api.schema_url)
    case, response_401 = _rejected_case(schema)
    operation = case.operation

    _infer_auth(case, response_401)

    assert operation.schema._inferred_security[operation.label] == [{"BearerAuth": []}]
