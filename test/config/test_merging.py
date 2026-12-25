from operator import attrgetter

import hypothesis
import pytest

from schemathesis.config import (
    ChecksConfig,
    NotAServerErrorConfig,
    PositiveDataAcceptanceConfig,
    SchemathesisConfig,
    SimpleCheckConfig,
    WarningsConfig,
)
from schemathesis.config._warnings import DEFAULT_DISPLAYED_WARNINGS
from schemathesis.core.warnings import SchemathesisWarning


@pytest.mark.parametrize(
    "configs, expected",
    [
        ([], ChecksConfig()),
        (
            [ChecksConfig(not_a_server_error=NotAServerErrorConfig(enabled=False))],
            ChecksConfig(not_a_server_error=NotAServerErrorConfig(enabled=False)),
        ),
        (
            [
                ChecksConfig(not_a_server_error=NotAServerErrorConfig(enabled=False)),
                ChecksConfig(
                    not_a_server_error=NotAServerErrorConfig(enabled=True),
                    status_code_conformance=SimpleCheckConfig(enabled=False),
                ),
            ],
            ChecksConfig(
                not_a_server_error=NotAServerErrorConfig(enabled=False),
                status_code_conformance=SimpleCheckConfig(enabled=False),
            ),
        ),
        (
            [
                ChecksConfig(not_a_server_error=NotAServerErrorConfig(enabled=False)),
                ChecksConfig(not_a_server_error=NotAServerErrorConfig(enabled=True, expected_statuses=[200, 201])),
            ],
            ChecksConfig(not_a_server_error=NotAServerErrorConfig(enabled=False, expected_statuses=[200, 201])),
        ),
        (
            [
                ChecksConfig(
                    not_a_server_error=NotAServerErrorConfig(enabled=False),
                ),
                ChecksConfig(
                    not_a_server_error=NotAServerErrorConfig(expected_statuses=[200, 201]),
                    positive_data_acceptance=PositiveDataAcceptanceConfig(enabled=False),
                ),
                ChecksConfig(
                    not_a_server_error=NotAServerErrorConfig(enabled=True),
                    status_code_conformance=SimpleCheckConfig(enabled=False),
                ),
            ],
            ChecksConfig(
                not_a_server_error=NotAServerErrorConfig(enabled=False, expected_statuses=[200, 201]),
                status_code_conformance=SimpleCheckConfig(enabled=False),
                positive_data_acceptance=PositiveDataAcceptanceConfig(enabled=False),
            ),
        ),
    ],
    ids=["empty", "single", "first-wins", "nested-merge", "override-project-defaults"],
)
def test_checks_config_from_hierarchy(configs, expected):
    assert ChecksConfig.from_hierarchy(configs) == expected


def test_checks_config_from_hierarchy_preserves_custom_check_config():
    file_config = ChecksConfig.from_dict({"CustomCheck": {"enabled": False, "threshold": 0.9}})
    cli_override = ChecksConfig()

    merged = ChecksConfig.from_hierarchy([cli_override, file_config])

    assert merged.get_by_name(name="CustomCheck").enabled is False
    assert merged.custom_kwargs["CustomCheck"] == {"threshold": 0.9}


TITLE = "Example API"
SCHEMA = {"info": {"title": TITLE}}


@pytest.mark.parametrize(
    ("top_level", "project", "read", "expected"),
    [
        (
            {"phases": {"coverage": {"enabled": False}}},
            {"phases": {"coverage": {"enabled": True}}},
            "phases.coverage.enabled",
            True,
        ),
        (
            {"phases": {"stateful": {"max-steps": 20}}},
            {"phases": {"stateful": {"max-steps": 6}}},
            "phases.stateful.max_steps",
            6,
        ),
        ({"workers": 4}, {"workers": 1}, "workers", 1),
        ({"tls-verify": False}, {"tls-verify": True}, "tls_verify", True),
        (
            {"generation": {"max-examples": 5}},
            {"generation": {"max-examples": 7}},
            "generation.max_examples",
            7,
        ),
        (
            {"warnings": {"low_valid_rate": {"threshold": 0.5}}},
            {"warnings": {"low_valid_rate": {"threshold": 0.2}}},
            "warnings.low_valid_rate.threshold",
            0.2,
        ),
    ],
    ids=[
        "coverage-enabled",
        "stateful-max-steps",
        "workers",
        "tls-verify",
        "control-neither-is-default",
        "low-valid-rate-threshold",
    ],
)
def test_project_block_wins_over_top_level(top_level, project, read, expected):
    config = SchemathesisConfig.from_dict({**top_level, "project": [{"title": TITLE, **project}]})

    assert attrgetter(read)(config.projects.get(SCHEMA)) == expected


def test_cli_override_wins_over_config_file():
    config = SchemathesisConfig.from_dict({"workers": 4})
    config.projects.override.update(workers=1)

    assert config.projects.get_default().workers == 1


MISSING_AUTH = SchemathesisWarning.MISSING_AUTH
LOW_VALID_RATE = SchemathesisWarning.LOW_VALID_RATE
RATE_LIMITED = SchemathesisWarning.RATE_LIMITED


@pytest.mark.parametrize(
    ("top_level", "project", "display", "fail_on"),
    [
        (False, True, DEFAULT_DISPLAYED_WARNINGS, []),
        (False, {"enabled": True}, DEFAULT_DISPLAYED_WARNINGS, []),
        (["rate_limited"], True, DEFAULT_DISPLAYED_WARNINGS, []),
        (False, {"fail-on": True}, DEFAULT_DISPLAYED_WARNINGS, DEFAULT_DISPLAYED_WARNINGS),
        (False, {"fail-on": ["missing_auth"]}, DEFAULT_DISPLAYED_WARNINGS, [MISSING_AUTH]),
        (
            False,
            {"fail-on": ["low_valid_rate"]},
            [*DEFAULT_DISPLAYED_WARNINGS, LOW_VALID_RATE],
            [LOW_VALID_RATE],
        ),
        (False, {"fail-on": False}, [], []),
        (False, {"fail-on": []}, [], []),
        (True, {"enabled": False, "fail-on": True}, [], []),
        ({"fail-on": True}, {"fail-on": False}, DEFAULT_DISPLAYED_WARNINGS, []),
        ({"fail-on": True}, {"fail-on": []}, DEFAULT_DISPLAYED_WARNINGS, []),
        ({"fail-on": True}, True, DEFAULT_DISPLAYED_WARNINGS, DEFAULT_DISPLAYED_WARNINGS),
        ({"fail-on": ["missing_auth"]}, {"display": ["missing_auth"]}, [MISSING_AUTH], [MISSING_AUTH]),
        (["rate_limited"], {"fail-on": ["missing_auth"]}, [RATE_LIMITED, MISSING_AUTH], [MISSING_AUTH]),
        (["rate_limited"], {"fail-on": ["low_valid_rate"]}, [RATE_LIMITED, LOW_VALID_RATE], [LOW_VALID_RATE]),
        (["low_valid_rate"], {"fail-on": True}, [LOW_VALID_RATE], [LOW_VALID_RATE]),
        ({"fail-on": ["missing_auth"]}, ["rate_limited"], [RATE_LIMITED], [MISSING_AUTH]),
        ({"fail-on": ["low_valid_rate"]}, True, [*DEFAULT_DISPLAYED_WARNINGS, LOW_VALID_RATE], [LOW_VALID_RATE]),
        (
            {"display": ["missing_auth"], "fail-on": ["missing_auth"]},
            True,
            DEFAULT_DISPLAYED_WARNINGS,
            [MISSING_AUTH],
        ),
        ({"fail-on": True}, ["low_valid_rate"], [LOW_VALID_RATE], [LOW_VALID_RATE]),
        ({"display": ["missing_auth"], "fail-on": True}, True, DEFAULT_DISPLAYED_WARNINGS, DEFAULT_DISPLAYED_WARNINGS),
        ({"fail-on": True}, False, [], []),
    ],
    ids=[
        "true-over-false",
        "enabled-over-false",
        "true-over-list",
        "fail-on-all-over-false",
        "fail-on-list-over-false",
        "fail-on-opt-in-over-false",
        "fail-on-false-over-false",
        "fail-on-empty-over-false",
        "disabled-with-fail-on-over-true",
        "fail-on-false-over-fail-on",
        "fail-on-empty-over-fail-on",
        "true-keeps-fail-on",
        "display-keeps-fail-on",
        "fail-on-list-adds-to-list",
        "fail-on-opt-in-adds-to-list",
        "fail-on-all-over-list",
        "list-hides-broader-fail-on",
        "true-shows-broader-fail-on",
        "true-keeps-fail-on-list",
        "opt-in-keeps-fail-on-all",
        "true-widens-fail-on-all",
        "disabled-over-fail-on-all",
    ],
)
def test_project_warnings_win_over_top_level(top_level, project, display, fail_on):
    config = SchemathesisConfig.from_dict({"warnings": top_level, "project": [{"title": TITLE, "warnings": project}]})

    assert config.projects.get(SCHEMA).warnings == WarningsConfig(display=display, fail_on=fail_on)


@pytest.mark.parametrize(
    ("top_level", "operation_value", "command_line", "display", "fail_on"),
    [
        (False, True, None, DEFAULT_DISPLAYED_WARNINGS, []),
        ({"fail-on": True}, True, None, DEFAULT_DISPLAYED_WARNINGS, DEFAULT_DISPLAYED_WARNINGS),
        ({"fail-on": True}, True, ["low_valid_rate"], [LOW_VALID_RATE], [LOW_VALID_RATE]),
        (False, False, True, DEFAULT_DISPLAYED_WARNINGS, []),
        (True, {"fail-on": ["missing_auth"]}, True, DEFAULT_DISPLAYED_WARNINGS, [MISSING_AUTH]),
        (True, {"fail-on": ["missing_auth"]}, ["missing_auth"], [MISSING_AUTH], [MISSING_AUTH]),
        ({"fail-on": True}, {"fail-on": False}, True, DEFAULT_DISPLAYED_WARNINGS, []),
        ({"fail-on": ["missing_auth"]}, {"display": ["missing_auth"]}, None, [MISSING_AUTH], [MISSING_AUTH]),
        (["rate_limited"], {"fail-on": ["missing_auth"]}, None, [RATE_LIMITED, MISSING_AUTH], [MISSING_AUTH]),
        ({"display": ["missing_auth"], "fail-on": True}, {"fail-on": False}, None, [MISSING_AUTH], []),
    ],
    ids=[
        "true-over-false",
        "true-keeps-fail-on",
        "command-line-opt-in-keeps-fail-on-all",
        "command-line-over-false",
        "command-line-keeps-fail-on",
        "command-line-list-keeps-fail-on",
        "command-line-keeps-disabled-fail-on",
        "display-keeps-fail-on",
        "fail-on-list-adds-to-list",
        "fail-on-false-keeps-display",
    ],
)
def test_operation_warnings_win_over_top_level(ctx, top_level, operation_value, command_line, display, fail_on):
    operation = ctx.openapi.load_operation("GET /users")
    config = SchemathesisConfig.from_dict(
        {"warnings": top_level, "operations": [{"include-name": "GET /users", "warnings": operation_value}]}
    )
    if command_line is not None:
        config.projects.override.update(warnings=WarningsConfig.from_value(command_line))

    project = config.projects.get(operation.schema.raw_schema)
    assert project.warnings_for(operation=operation) == WarningsConfig(display=display, fail_on=fail_on)


def test_first_matching_operation_block_wins(ctx):
    operation = ctx.openapi.load_operation("GET /users")
    config = SchemathesisConfig.from_dict(
        {
            "operations": [
                {"include-name": "GET /users", "enabled": True},
                {"include-name": "GET /users", "enabled": False},
            ]
        }
    )

    assert config.projects.get_default().operations.get_for_operation(operation).enabled is True


def test_hypothesis_settings_set_to_default_values_are_explicit():
    config = SchemathesisConfig.from_dict({"suppress-health-check": [], "generation": {"deterministic": False}})
    config.projects.override.generation.update(max_examples=100, no_shrink=False, database="none")

    assert config.projects.get(SCHEMA).explicit_hypothesis_settings() == {
        "suppress_health_check",
        "derandomize",
        "max_examples",
        "phases",
        "database",
    }


def test_hypothesis_settings_left_unset_are_not_explicit():
    config = SchemathesisConfig.from_dict({"workers": 2})

    assert config.projects.get(SCHEMA).explicit_hypothesis_settings() == set()


@pytest.mark.usefixtures("hypothesis_ci_profile")
@pytest.mark.parametrize("phase", [None, "stateful"])
@pytest.mark.parametrize("deterministic", [False, True])
def test_cli_hypothesis_settings_skip_ci_profile(phase, deterministic):
    config = SchemathesisConfig.from_dict({"generation": {"deterministic": deterministic}}).projects.default
    settings = config.get_hypothesis_settings(phase=phase, apply_ci_profile=False)

    database = None if deterministic else hypothesis.settings.get_profile("default").database
    assert (settings.derandomize, settings.database, settings.print_blob, settings.suppress_health_check) == (
        deterministic,
        database,
        False,
        (),
    )
