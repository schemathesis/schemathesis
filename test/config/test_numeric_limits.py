import pytest
from fastapi import FastAPI
from flask import jsonify

import schemathesis
from schemathesis.config import ConfigError, GenerationConfig, OperationConfig, ProjectConfig, SchemathesisConfig
from schemathesis.config._validator import CONFIG_VALIDATOR
from schemathesis.engine import from_schema
from schemathesis.engine.events import NonFatalError
from schemathesis.generation import GenerationMode
from schemathesis.generation.metrics import METRICS

SCOPES = ["root", "project", "operation", "project-operation"]


def at_scope(scope, options):
    if scope == "root":
        return options
    if scope == "project":
        return {"project": [{"title": "Example", **options}]}
    operation = {"include-path": "/items", **options}
    if scope == "operation":
        return {"operations": [operation]}
    assert scope == "project-operation"
    return {"project": [{"title": "Example", "operations": [operation]}]}


def max_examples_at(phase, value):
    generation = {"generation": {"max-examples": value}}
    return generation if phase is None else {"phases": {phase: generation}}


def load_project(data):
    return SchemathesisConfig.from_dict(data).projects.get({"info": {"title": "Example"}})


@pytest.fixture
def operation(ctx):
    return ctx.openapi.load_operation("GET /items", {"responses": {"200": {"description": "OK"}}})


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("phase", [None, "fuzzing"], ids=["generation", "fuzzing"])
def test_non_positive_max_examples_in_fuzzing(operation, scope, phase, value):
    project = load_project(at_scope(scope, max_examples_at(phase, value)))
    with pytest.raises(ConfigError, match=f"'max-examples' -> Must be at least 1, but got {value}"):
        project.get_hypothesis_settings(operation=operation, phase="fuzzing")


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.parametrize("scope", ["root", "project"])
@pytest.mark.parametrize("phase", [None, "stateful"], ids=["generation", "stateful"])
def test_non_positive_max_examples_in_stateful(scope, phase, value):
    project = load_project(at_scope(scope, max_examples_at(phase, value)))
    with pytest.raises(ConfigError, match=f"'max-examples' -> Must be at least 1, but got {value}"):
        project.get_hypothesis_settings(phase="stateful")


@pytest.mark.parametrize("value", [0, -1, 1, 25])
@pytest.mark.parametrize("scope", SCOPES)
def test_examples_phase_keeps_ignored_max_examples(operation, scope, value):
    data = at_scope(scope, max_examples_at("examples", value))
    project = load_project(data)
    generation = project.generation_for(operation=operation, phase="examples")
    assert generation.max_examples == value
    assert generation._source_keys == {"max_examples"}
    # Other phases do not see it
    assert project.generation_for(operation=operation, phase="fuzzing").max_examples is None
    project.get_hypothesis_settings(operation=operation, phase="fuzzing")
    project.get_hypothesis_settings(phase="stateful")


@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
def test_positive_max_examples_overrides_non_positive(phase):
    data = {"generation": {"max-examples": 0}, "phases": {phase: {"generation": {"max-examples": 2}}}}
    assert load_project(data).get_hypothesis_settings(phase=phase).max_examples == 2


def test_command_line_max_examples_overrides_non_positive():
    config = SchemathesisConfig.from_dict({"generation": {"max-examples": 0}})
    config.projects.override.generation.update(max_examples=3)
    project = config.projects.get_default()
    assert project.get_hypothesis_settings(phase="fuzzing").max_examples == 3


@pytest.mark.parametrize("value", [0, -1, 5])
def test_max_examples_in_coverage_phase(value):
    with pytest.raises(ConfigError, match="`max-examples` has no effect in the coverage phase"):
        SchemathesisConfig.from_dict(max_examples_at("coverage", value))


@pytest.mark.parametrize("phase", [None, "examples", "fuzzing"], ids=["generation", "examples", "fuzzing"])
@pytest.mark.parametrize("value", [None, False, True, "1", 0.5], ids=["null", "false", "true", "string", "fraction"])
def test_invalid_max_examples_types(phase, value):
    with pytest.raises(ConfigError, match="'max-examples' -> Must be an integer"):
        SchemathesisConfig.from_dict(max_examples_at(phase, value))


@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_max_examples_in_python_config(value):
    project = ProjectConfig(generation=GenerationConfig(max_examples=value))
    with pytest.raises(ConfigError, match="'max-examples' -> Must be at least 1"):
        project.get_hypothesis_settings(phase="fuzzing")


GENERATION_CONFIGS = pytest.mark.parametrize(
    "create",
    [
        GenerationConfig,
        lambda: GenerationConfig(max_examples=5, no_shrink=True),
        lambda: GenerationConfig.from_dict({"max-examples": 5, "codec": "ascii"}),
    ],
    ids=["default", "python", "mapping"],
)


@GENERATION_CONFIGS
@pytest.mark.parametrize(
    "changes",
    [
        {"max_examples": 0},
        {"modes": [GenerationMode.NEGATIVE], "max_examples": 0},
        {"modes": [GenerationMode.NEGATIVE], "max_examples": -1},
        {
            "modes": [GenerationMode.NEGATIVE],
            "max_examples": 0,
            "no_shrink": False,
            "codec": "utf-16",
            "database": "none",
        },
    ],
    ids=["zero", "mode-zero", "mode-negative", "many"],
)
def test_generation_update_keeps_non_positive_max_examples(create, changes):
    config = create()
    source_keys = config._source_keys

    config.update(**changes)

    assert {name: getattr(config, name) for name in changes} == changes
    assert config._source_keys == source_keys | set(changes)
    assert config._is_default is False


@GENERATION_CONFIGS
@pytest.mark.parametrize(
    "changes",
    [
        {"max_examples": "ten"},
        {"modes": ["negative"], "max_examples": "ten"},
        {"modes": ["negative"], "max_examples": True},
        {"modes": ["unknown"], "max_examples": 10},
        {"modes": ["unknown"], "max_examples": 0},
        {"modes": ["negative", "unknown"]},
        {"modes": ["negative"], "max_examples": "ten", "no_shrink": False, "codec": "utf-16", "database": "none"},
    ],
    ids=["string", "mode-string", "mode-boolean", "bad-mode", "bad-mode-zero", "bad-second-mode", "many"],
)
def test_rejected_generation_update_changes_nothing(create, changes):
    config = create()
    fields = {name: getattr(config, name) for name in GenerationConfig.__slots__}
    modes = list(config.modes)
    source_keys = config._source_keys

    with pytest.raises(ConfigError):
        config.update(**changes)

    assert {name: getattr(config, name) for name in GenerationConfig.__slots__} == fields
    assert config.modes == modes
    assert config._source_keys == source_keys


@pytest.fixture
def items_app(ctx):
    operation = {
        "operationId": "getItems",
        "parameters": [{"in": "query", "name": "q", "schema": {"type": "string"}, "example": "known"}],
        "responses": {"200": {"description": "OK", "links": {"next": {"operationId": "getItems"}}}},
    }
    app = ctx.openapi.make_flask_app({"/items": {"get": operation}})

    @app.route("/items")
    def items():
        return jsonify([])

    return app


def run_after_update(app, *, data, section, value, phase):
    schema = schemathesis.openapi.from_wsgi("/openapi.json", app, config=SchemathesisConfig.from_dict(data))
    config = schema.config
    owner = config if section is None else getattr(config.phases, section)
    owner.generation.update(max_examples=value)
    config.phases.update(phases=[phase])
    errors = [event.value for event in from_schema(schema).execute() if isinstance(event, NonFatalError)]
    return errors, app.config["captured_requests"]


@pytest.mark.parametrize(
    ("data", "section", "value", "phase"),
    [
        ({}, "examples", 0, "examples"),
        ({}, "examples", -1, "examples"),
        ({}, None, 0, "examples"),
        ({}, None, 0, "coverage"),
        (max_examples_at("fuzzing", 2), None, 0, "fuzzing"),
    ],
    ids=["examples-zero", "examples-negative", "global-examples", "global-coverage", "global-overridden"],
)
def test_updated_max_examples_ignored_when_unused(items_app, data, section, value, phase):
    errors, requests = run_after_update(items_app, data=data, section=section, value=value, phase=phase)
    assert errors == []
    assert requests


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.parametrize(
    ("section", "phase"),
    [(None, "fuzzing"), ("fuzzing", "fuzzing"), (None, "stateful"), ("stateful", "stateful")],
    ids=["global-fuzzing", "fuzzing", "global-stateful", "stateful"],
)
def test_updated_max_examples_rejected_when_used(items_app, section, phase, value):
    errors, requests = run_after_update(items_app, data={}, section=section, value=value, phase=phase)
    assert [type(error) for error in errors] == [ConfigError]
    assert f"'max-examples' -> Must be at least 1, but got {value}" in str(errors[0])
    assert requests == []


def test_combined_generation_update():
    config = GenerationConfig()
    config.update(modes=["negative"], max_examples=1, no_shrink=True, maximize=METRICS.get_all())
    assert config.modes == [GenerationMode.NEGATIVE]
    assert config.max_examples == 1
    assert config.no_shrink is True
    assert config.maximize == METRICS.get_all()
    assert config._source_keys == {"modes", "max_examples", "no_shrink", "maximize"}
    assert config._is_default is False


@pytest.mark.parametrize("value", [0, 0.0, -0.0], ids=["integer", "float", "negative-zero"])
@pytest.mark.parametrize("scope", SCOPES)
def test_zero_request_timeout(scope, value):
    data = at_scope(scope, {"request-timeout": value})
    with pytest.raises(ConfigError, match="'request-timeout' -> Must be greater than 0"):
        SchemathesisConfig.from_dict(data)
    assert not CONFIG_VALIDATOR.is_valid(data)


@pytest.mark.parametrize("scope", SCOPES)
def test_negative_request_timeout(scope):
    with pytest.raises(ConfigError, match="Value out of range") as exc:
        SchemathesisConfig.from_dict(at_scope(scope, {"request-timeout": -0.25}))
    assert "'request-timeout'" in str(exc.value)


@pytest.mark.parametrize("value", [None, False, True, "1"], ids=["null", "false", "true", "string"])
def test_invalid_request_timeout_types(value):
    with pytest.raises(ConfigError, match="'request-timeout' -> Must be a number"):
        SchemathesisConfig.from_dict({"request-timeout": value})


@pytest.mark.parametrize("value", [0, -0.25])
@pytest.mark.parametrize("constructor", [ProjectConfig, OperationConfig])
def test_non_positive_request_timeout_constructor(constructor, value):
    with pytest.raises(ConfigError, match="'request-timeout' -> Must be greater than 0"):
        constructor(request_timeout=value)


@pytest.mark.parametrize("value", [0, -0.25])
def test_non_positive_request_timeout_update(value):
    config = ProjectConfig(request_timeout=0.5)
    with pytest.raises(ConfigError, match="'request-timeout' -> Must be greater than 0"):
        config.update(base_url="http://127.0.0.1", request_timeout=value)
    assert config.request_timeout == 0.5
    assert config.base_url is None
    assert config._source_keys == frozenset()


@pytest.mark.parametrize("loader", ["from_wsgi", "from_asgi"])
def test_fractional_request_timeout_in_process(ctx, loader):
    if loader == "from_wsgi":
        app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": {"200": {"description": "OK"}}}}})

        @app.route("/items")
        def items():
            return jsonify([])
    else:
        app = FastAPI()

        @app.get("/items")
        def items():
            return []

    config = SchemathesisConfig.from_dict({"request-timeout": 0.5})
    schema = getattr(schemathesis.openapi, loader)("/openapi.json", app, config=config)
    assert schema["/items"]["GET"].Case().call().status_code == 200


def test_numeric_defaults_and_python_unset_values():
    default = SchemathesisConfig.from_dict({}).projects.get_default()
    assert default.generation.max_examples is None
    assert default.request_settings_for().timeout is None
    assert default.request_settings_for().network_timeout == 10
    assert GenerationConfig(max_examples=None).max_examples is None
    assert OperationConfig(request_timeout=None).request_timeout is None

    project = ProjectConfig(request_timeout=0.5, generation=GenerationConfig(max_examples=1))
    project.update(request_timeout=None)
    project.generation.update(max_examples=None)
    assert project.request_timeout == 0.5
    assert project.generation.max_examples == 1


@pytest.mark.parametrize("timeout", [0.001, 0.5, 1, 10])
def test_numeric_limits_inheritance_and_overrides(operation, timeout):
    project = load_project(
        {
            "request-timeout": 10,
            "generation": {"max-examples": 100},
            "project": [
                {
                    "title": "Example",
                    "generation": {"max-examples": 20},
                    "operations": [
                        {
                            "include-path": "/items",
                            "request-timeout": timeout,
                            "phases": {"fuzzing": {"generation": {"max-examples": 1}}},
                        }
                    ],
                }
            ],
        }
    )
    assert project.generation_for(operation=operation, phase="fuzzing").max_examples == 1
    assert project.get_hypothesis_settings(operation=operation, phase="fuzzing").max_examples == 1
    assert project.generation_for(operation=operation, phase="stateful").max_examples == 20
    assert project.request_timeout_for(operation=operation) == timeout
    assert project.request_timeout_for() == 10
