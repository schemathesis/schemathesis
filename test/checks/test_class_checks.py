import datetime
import re

import pytest
from flask import jsonify, request

import schemathesis
from schemathesis.checks import ChecksConfig, ClassBasedChecks, collect_after_run_failures
from schemathesis.config import ConfigError
from schemathesis.core.errors import IncorrectUsage
from schemathesis.core.failures import FailureGroup, ResponseTimeExceeded
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.meta import CaseMetadata, FuzzingPhaseData, GenerationInfo, PhaseInfo, TestPhase

_EMPTY_CONFIG = ChecksConfig()


def _shared_fail(message):
    raise AssertionError(message)


def _after_response(self, ctx, response, case):
    return None


def _after_run(self, ctx):
    return None


def _register(name, methods):
    return schemathesis.check(type(name, (), methods))


@pytest.mark.parametrize(
    ("methods", "as_response", "as_run"),
    [
        ({"after_response": _after_response, "after_run": _after_run}, True, True),
        ({"after_response": _after_response}, True, False),
        ({"after_run": _after_run}, False, True),
    ],
    ids=["both", "response-only", "run-only"],
)
def test_check_methods_decide_when_the_check_runs(methods, as_response, as_run):
    _register("Check", methods)
    class_based_checks = ClassBasedChecks.from_registry(_EMPTY_CONFIG)
    assert [name for name, *_ in class_based_checks.for_responses()] == (["Check"] if as_response else [])
    assert [name for name, _ in class_based_checks.for_run()] == (["Check"] if as_run else [])


def test_after_run_failures_are_distinct_per_check(ctx):
    @schemathesis.check
    class CheckA:
        def after_run(self, ctx):
            _shared_fail("boom")

    @schemathesis.check
    class CheckB:
        def after_run(self, ctx):
            _shared_fail("boom")

    schema = ctx.openapi.load_schema({"/test": {"get": {}}})
    class_based_checks = ClassBasedChecks.from_registry(schema.config.checks_config_for())
    failures = collect_after_run_failures(schema.config, class_based_checks)

    assert len(failures) == 2
    assert len(set(failures)) == 2


@pytest.mark.parametrize(
    ("headers", "expected_headers"),
    [({"X-Token": "secret"}, {"x-token": "secret"}), (None, None)],
    ids=["headers-configured", "no-headers"],
)
def test_after_run_receives_run_settings(ctx, headers, expected_headers):
    received = []

    @schemathesis.check
    class Recorder:
        def after_run(self, ctx):
            internals = ctx.internals
            received.append((internals.auth, internals.headers, internals.transport_kwargs))

    schema = ctx.openapi.load_schema({"/test": {"get": {}}})
    schema.config.update(headers=headers, basic_auth=("user", "pass"))
    class_based_checks = ClassBasedChecks.from_registry(schema.config.checks_config_for())

    assert collect_after_run_failures(schema.config, class_based_checks, transport_kwargs={"timeout": 5}) == []
    assert received == [(("user", "pass"), expected_headers, {"timeout": 5})]


def test_after_run_errors_become_failures(ctx):
    @schemathesis.check
    class Broken:
        def after_run(self, ctx):
            raise ValueError("boom")

    @schemathesis.check
    class Asserting:
        def after_run(self, ctx):
            raise AssertionError("never reached")

    schema = ctx.openapi.load_schema({"/test": {"get": {}}})
    class_based_checks = ClassBasedChecks.from_registry(schema.config.checks_config_for())
    failures = collect_after_run_failures(schema.config, class_based_checks)

    assert [(failure.operation, failure.title, failure.message, type(failure.exception)) for failure in failures] == [
        (None, "Check `Broken` raised an unexpected error", "ValueError: boom", ValueError),
        (None, "Custom check failed: `Asserting`", "never reached", AssertionError),
    ]


def test_reregistering_check_from_same_module_is_allowed():
    schemathesis.check(type("Dup", (), {"__module__": "pkg_a", "after_run": lambda self, ctx: None}))
    schemathesis.check(type("Dup", (), {"__module__": "pkg_a", "after_run": lambda self, ctx: None}))
    assert "Dup" in ClassBasedChecks.from_registry(_EMPTY_CONFIG).instances


def test_check_name_collision_with_builtin_raises():
    with pytest.raises(IncorrectUsage, match="already registered"):
        schemathesis.check(type("not_a_server_error", (), {"after_response": lambda self, c, r, ca: None}))


def test_get_by_name_does_not_mutate_unknown():
    config = ChecksConfig()
    config.get_by_name(name="SomeClassCheck")
    assert "SomeClassCheck" not in config._unknown


def test_unknown_check_name_in_config_raises():
    config = ChecksConfig.from_dict({"DefinitelyNotARegisteredCheck": {"threshold": 0.5}})
    with pytest.raises(ConfigError, match="DefinitelyNotARegisteredCheck"):
        ClassBasedChecks.from_registry(config)


def test_function_check_is_not_instantiated():
    @schemathesis.check
    def plain(ctx, response, case):
        return None

    assert "plain" not in ClassBasedChecks.from_registry(_EMPTY_CONFIG).instances


@pytest.mark.parametrize(
    ("methods", "match"),
    [
        (
            {"after_response_extra": _after_response},
            "`Invalid` defines an unknown check method `after_response_extra`. "
            "Available check methods are: `after_response`, `after_run`.",
        ),
        (
            {"helper": lambda self: None},
            "`Invalid` does not implement any check method. Define at least one of: `after_response`, `after_run`.",
        ),
        (
            {"after_response": lambda self, ctx: None},
            "`Invalid.after_response` must accept 3 arguments (ctx, response, case) but takes 1.",
        ),
    ],
    ids=["unknown-method", "no-method", "wrong-arity"],
)
def test_invalid_class_is_rejected(methods, match):
    with pytest.raises(IncorrectUsage, match=re.escape(match)):
        _register("Invalid", methods)


@pytest.mark.parametrize(
    "methods",
    [
        {"after_run": lambda self, ctx, *args: None},
        {"after_run": lambda self, ctx, **kwargs: None},
        {"after_run": _after_run, "after_seconds": 5},
    ],
    ids=["var-positional", "var-keyword", "non-callable-after-attribute"],
)
def test_valid_class_is_accepted(methods):
    _register("Valid", methods)
    assert "Valid" in ClassBasedChecks.from_registry(_EMPTY_CONFIG).instances


@pytest.mark.parametrize(
    ("config", "expected"),
    [({"Configurable": {"threshold": 0.9}}, 0.9), ({}, 0.1)],
    ids=["receives-config-kwargs", "uses-default-when-no-config-kwargs"],
)
def test_check_init_kwargs(config, expected):
    received = {}

    @schemathesis.check
    class Configurable:
        def __init__(self, *, threshold: float = 0.1):
            received["threshold"] = threshold

        def after_run(self, ctx):
            pass

    ClassBasedChecks.from_registry(config=ChecksConfig.from_dict(config))
    assert received["threshold"] == expected


def test_disabled_check_is_not_instantiated():
    @schemathesis.check
    class Disabled:
        def __init__(self):
            raise AssertionError("should not instantiate")

        def after_run(self, ctx):
            pass

    config = ChecksConfig()
    config.update(excluded_check_names=["Disabled"])
    class_based_checks = ClassBasedChecks.from_registry(config=config)

    assert "Disabled" not in class_based_checks.instances


def test_check_init_unknown_kwargs_raise_error():
    @schemathesis.check
    class NoKwargs:
        def __init__(self):
            pass

        def after_run(self, ctx):
            pass

    config = ChecksConfig.from_dict({"NoKwargs": {"irrelevant": 42, "other": 1}})
    with pytest.raises(
        ConfigError,
        match=re.escape(
            "Check 'NoKwargs' does not accept config key(s): irrelevant, other. "
            "'NoKwargs' defines no configurable __init__ parameters."
        ),
    ):
        ClassBasedChecks.from_registry(config=config)


def test_check_with_var_kwargs_accepts_any_config_kwargs():
    received = {}

    @schemathesis.check
    class VarKwargs:
        def __init__(self, **kwargs):
            received.update(kwargs)

        def after_run(self, ctx):
            pass

    config = ChecksConfig.from_dict({"VarKwargs": {"threshold": 0.5, "extra": "yes"}})
    ClassBasedChecks.from_registry(config=config)
    assert received == {"threshold": 0.5, "extra": "yes"}


def test_check_init_unknown_key_with_one_known_shows_singular():
    @schemathesis.check
    class OneKnown:
        def __init__(self, *, threshold: float = 0.1):
            pass

        def after_run(self, ctx):
            pass

    config = ChecksConfig.from_dict({"OneKnown": {"threshold": 0.5, "unknown_key": 1}})
    with pytest.raises(ConfigError, match="Valid key: threshold"):
        ClassBasedChecks.from_registry(config=config)


def test_check_init_unknown_key_with_multiple_known_shows_plural():
    @schemathesis.check
    class TwoKnown:
        def __init__(self, *, min_count: int = 1, threshold: float = 0.1):
            pass

        def after_run(self, ctx):
            pass

    config = ChecksConfig.from_dict({"TwoKnown": {"unknown_key": 1}})
    with pytest.raises(ConfigError, match="Valid keys: min_count, threshold"):
        ClassBasedChecks.from_registry(config=config)


def test_custom_kwargs_populated_from_checks_config_from_dict():
    config = ChecksConfig.from_dict({"MyCheck": {"threshold": 0.9, "enabled": True}})
    assert config.custom_kwargs == {"MyCheck": {"threshold": 0.9}}


def test_check_init_exception_wrapped_in_config_error():
    @schemathesis.check
    class Broken:
        def __init__(self):
            raise ValueError("boom")

        def after_run(self, ctx):
            pass

    with pytest.raises(ConfigError, match="Failed to initialize check 'Broken': boom"):
        ClassBasedChecks.from_registry(_EMPTY_CONFIG)


@pytest.mark.parametrize("argument", ["checks", "additional_checks"])
def test_check_instance_in_call_and_validate(ctx, argument):
    app = ctx.openapi.make_flask_app({"/value": {"get": {}}})

    @app.route("/value")
    def value():
        return jsonify({"value": 1})

    calls = []

    @schemathesis.check
    class ExpectedValue:
        def __init__(self, *, expected: int = 1):
            self.expected = expected

        def after_response(self, ctx, response, case):
            calls.append(self.expected)
            if response.json()["value"] != self.expected:
                raise AssertionError(f"Expected {self.expected}")

    case = ctx.openapi.load_app_schema(app)["/value"]["GET"].Case()

    with pytest.raises(FailureGroup) as exc:
        case.call_and_validate(**{argument: [ExpectedValue(expected=2)]})

    assert [(failure.title, failure.message) for failure in exc.value.exceptions] == [
        ("Custom check failed: `ExpectedValue`", "Expected 2")
    ]
    # The explicit instance replaces the one built from the registry.
    assert calls == [2]


def test_standalone_validation_passes_case_phase_to_class_check(ctx, response_factory):
    seen_phases = []

    @schemathesis.check
    class RecordPhase:
        def after_response(self, ctx, response, case):
            seen_phases.append(ctx.phase)

    operation = ctx.openapi.load_operation("GET /test")
    case = operation.Case(
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.POSITIVE),
            components={},
            phase=PhaseInfo(
                name=TestPhase.FUZZING,
                data=FuzzingPhaseData(
                    description="",
                    parameter=None,
                    parameter_location=None,
                    location=None,
                ),
            ),
        )
    )

    case.validate_response(response_factory.requests(status_code=200))

    assert seen_phases == [PhaseName.FUZZING]


def test_class_based_check_fires_exactly_once_in_validate_response(ctx, response_factory):
    call_count = []

    @schemathesis.check
    class Counter:
        def after_response(self, ctx, response, case):
            call_count.append(1)

    operation = ctx.openapi.load_operation("GET /test")
    case = operation.Case()

    case.validate_response(response_factory.requests(status_code=200))

    assert len(call_count) == 1


def test_max_response_time_runs_in_validate_response(ctx, response_factory):
    schema = ctx.openapi.load_schema({"/test": {"get": {}}})
    schema.config.checks.update(max_response_time=0.001)
    case = schema["/test"]["GET"].Case()
    response = response_factory.requests(status_code=200)
    response.elapsed = datetime.timedelta(seconds=2)

    with pytest.raises(FailureGroup) as exc:
        case.validate_response(response)

    assert any(isinstance(failure, ResponseTimeExceeded) for failure in exc.value.exceptions)


def test_disabled_class_based_check_skipped_in_validate_response(ctx, response_factory):
    called = []

    @schemathesis.check
    class ShouldSkip:
        def after_response(self, ctx, response, case):
            called.append(1)

    schema = ctx.openapi.load_schema({"/test": {"get": {}}})
    schema.config.checks.update(excluded_check_names=["ShouldSkip"])
    case = schema["/test"]["GET"].Case()

    case.validate_response(response_factory.requests(status_code=200))

    assert called == []


def test_extra_request_replaces_path_parameters_and_body(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{id}": {
                "put": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
                }
            }
        }
    )

    @app.route("/items/<int:item_id>", methods=["PUT"])
    def update_item(item_id):
        return jsonify({"id": item_id, "body": request.json})

    sent = []

    def send_other_item(ctx, response, case):
        sent.append(ctx.send(case, path_parameters={"id": 2}, body={"name": "other"}).json())

    schema = ctx.openapi.load_app_schema(app)
    case = schema["/items/{id}"]["PUT"].Case(path_parameters={"id": 1}, body={"name": "checked"})
    case.call_and_validate(checks=[send_other_item])

    assert sent == [{"id": 2, "body": {"name": "other"}}]


def _set_headers(case):
    case.headers.update({"X-Tenant": "hook", "Authorization": "Bearer hook"})


def _remove_tenant(case):
    case.headers.pop("X-Tenant", None)


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("hook", ["map_case", "before_call"])
@pytest.mark.parametrize(
    ("edit", "original", "replaced"),
    [(_set_headers, ["hook", "Bearer hook"], "config"), (_remove_tenant, [None, "Bearer secret"], None)],
    ids=["set", "removed"],
)
def test_extra_request_without_auth_keeps_header_edits_of_hooks(ctx, hook, edit, original, replaced):
    app = ctx.openapi.make_flask_app({"/value": {"get": {}}})

    @app.route("/value")
    def value():
        return jsonify([request.headers.get("X-Tenant"), request.headers.get("Authorization")])

    if hook == "map_case":

        @schemathesis.hook
        def map_case(context, case):
            edit(case)
            return case
    else:

        @schemathesis.hook
        def before_call(context, case, kwargs):
            edit(case)

    headers = {"X-Tenant": "config", "Authorization": "Bearer secret"}
    schema = ctx.openapi.load_app_schema(app)
    schema.config.update(headers=headers)
    (case,) = generate_many(schema["/value"]["GET"].as_strategy(), 1)
    copies = []

    def send_copies(ctx, response, case):
        copies.append(ctx.send(case, auth=None).json())
        copies.append(ctx.send(case, auth=None, headers={"X-Other": "1"}).json())

    assert case.call_and_validate(headers=headers, checks=[send_copies]).json() == original
    assert copies == [[original[0], None], [replaced, None]]


def test_failure_after_extra_requests_shows_every_response(ctx):
    app = ctx.openapi.make_flask_app({"/value": {"get": {}}})

    @app.route("/value")
    def old_value():
        return jsonify({"version": "old"})

    @app.route("/v2/value")
    def second_value():
        return jsonify({"version": "v2"})

    @app.route("/v3/value")
    def third_value():
        return jsonify({"version": "v3"})

    api = ctx.openapi.serve(app)

    def compare_versions(ctx, response, case):
        ctx.send(case, base_url=f"{api.base_url}/v2", label="candidate")
        ctx.send(case, base_url=f"{api.base_url}/v3")
        raise AssertionError("Versions differ")

    case = schemathesis.openapi.from_url(api.schema_url)["/value"]["GET"].Case()

    with pytest.raises(FailureGroup) as exc:
        case.call_and_validate(checks=[compare_versions], params={"page": "2"})

    assert exc.value.message == (
        "Schemathesis found 1 distinct failure\n\n"
        "- ST901 Custom check failed: `compare_versions`\n\n"
        "    Versions differ\n\n"
        "[200] OK:\n\n"
        '    `{"version":"old"}`\n\n'
        "[200] OK (candidate):\n\n"
        '    `{"version":"v2"}`\n\n'
        "[200] OK:\n\n"
        '    `{"version":"v3"}`\n\n'
        "Reproduce with:\n\n"
        f"    curl -X GET '{api.base_url}/value?page=2'\n"
        "    # candidate\n"
        f"    curl -X GET '{api.base_url}/v2/value?page=2'\n"
        f"    curl -X GET '{api.base_url}/v3/value?page=2'\n\n"
    )
