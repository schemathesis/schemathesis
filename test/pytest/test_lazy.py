import re
import subprocess
import sys

import pytest

from schemathesis.generation.modes import GenerationMode
from test.apps.catalog.openapi import basic


def test_deadline_is_none(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
def test_no_settings(case):
    assert settings().deadline is None

@settings(max_examples=1)
@lazy_schema.parametrize()
def test_inner_settings(case):
    assert settings().deadline is None

@lazy_schema.parametrize()
@settings(max_examples=1)
def test_outer_settings(case):
    assert settings().deadline is None
"""
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=3)


def test_with_settings(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@settings(phases=[])
@lazy_schema.parametrize()
def test_(request, case):
    request.config.HYPOTHESIS_CASES += 1
"""
    )
    result = testdir.runpytest("-v", "-s")
    result.assert_outcomes(passed=1, skipped=1)
    result.stdout.re_match_lines([r"test_with_settings.py::test_ PASSED", r".*1 passed"])
    result.stdout.re_match_lines([r"Hypothesis calls: 0$"])


def test_invalid_operation(testdir, hypothesis_max_examples):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
def test_(request, case):
    request.config.HYPOTHESIS_CASES += 1
""",
        paths={
            "/valid": {
                "get": {
                    "parameters": [{"type": "integer", "name": "id", "in": "query", "required": True}],
                }
            },
            "/invalid": {
                "get": {
                    "parameters": [{"type": "int", "name": "id", "in": "query", "required": True}],
                }
            },
            "/users": {"get": {}},
        },
        generation_modes=[GenerationMode.POSITIVE],
    )
    result = testdir.runpytest("-v", "-rf")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.re_match_lines(
        [
            r"test_invalid_operation.py::test_\[GET /valid\] SUBPASSED +\[ 25%\]",
            r"test_invalid_operation.py::test_\[GET /invalid\] SUBFAILED +\[ 50%\]",
            r"test_invalid_operation.py::test_\[GET /users\] SUBPASSED +\[ 75%\]",
            r"test_invalid_operation.py::test_ PASSED +\[100%\]",
        ]
    )
    # 100 for /valid, 1 for /users; /invalid yields no positive case (required `id` has no valid value)
    hypothesis_calls = (hypothesis_max_examples or 100) + 4
    result.stdout.re_match_lines([rf"Hypothesis calls: {hypothesis_calls}$"])


def test_malformed_media_type_beside_valid_one(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
@settings(max_examples=1)
def test_(case):
    pass
""",
        schema_name="simple_openapi.yaml",
        paths={
            "/payload": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application.json": {"schema": {"type": "object"}},
                            "application/json": {"schema": {"type": "object"}},
                        },
                    },
                }
            }
        },
    )
    result = testdir.runpytest("-v", "-rf")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.re_match_lines([r".*Malformed media type: `application.json`"])


def test_with_fixtures(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@pytest.fixture
def another():
    return 1

@lazy_schema.parametrize()
def test_(request, case, another):
    request.config.HYPOTHESIS_CASES += 1
    assert another == 1
"""
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=1)
    result.stdout.re_match_lines([r"test_with_fixtures.py::test_ PASSED", r".*1 passed"])
    result.stdout.re_match_lines([r"Hypothesis calls: 13$"])


def test_with_parametrize_filters(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.include(path_regex="/first").parametrize()
def test_a(request, case):
    request.config.HYPOTHESIS_CASES += 1
    assert case.operation.path == "/first"

@lazy_schema.include(method="POST").parametrize()
def test_b(request, case):
    request.config.HYPOTHESIS_CASES += 1
    assert case.method == "POST"

@lazy_schema.include(tag="foo").parametrize()
def test_c(request, case):
    request.config.HYPOTHESIS_CASES += 1
    assert case.operation.path == "/second"
    assert case.method == "GET"

@lazy_schema.include(operation_id="updateThird").parametrize()
def test_d(request, case):
    request.config.HYPOTHESIS_CASES += 1
    assert case.operation.path == "/third"
    assert case.method == "PUT"
""",
        paths={
            "/first": {
                "post": {"tags": ["bar"]},
                "get": {"tags": ["baz"]},
            },
            "/second": {
                "post": {},
                "get": {"tags": ["foo"]},
            },
            "/third": {"put": {"operationId": "updateThird"}},
        },
        tags=[{"name": "foo"}, {"name": "bar"}],
        generation_modes=[GenerationMode.POSITIVE],
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=4)
    result.stdout.re_match_lines(
        [
            r"test_with_parametrize_filters.py::test_a PASSED",
            r"test_with_parametrize_filters.py::test_b PASSED",
            r"test_with_parametrize_filters.py::test_c PASSED",
            r"test_with_parametrize_filters.py::test_d PASSED",
            r".*4 passed",
        ]
    )
    result.stdout.re_match_lines([r"Hypothesis calls: 12$"])


def test_with_schema_filters(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema").include(path_regex="/pets", method="POST")

@lazy_schema.parametrize()
def test_a(request, case):
    request.config.HYPOTHESIS_CASES += 1
    assert case.operation.path == "/pets"
    assert case.method == "POST"
""",
        paths={
            "/pets": {"post": {}},
            "/users": {"get": {}},
        },
        generation_modes=[GenerationMode.POSITIVE],
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=1)
    result.stdout.re_match_lines([r"test_with_schema_filters.py::test_a PASSED"])
    result.stdout.re_match_lines([r"Hypothesis calls: 2$"])


@pytest.mark.parametrize(
    "config",
    [{}, {"operations": [{"include-path": "/api/write_only", "request-timeout": 5}]}],
    ids=["no-config", "operations-config"],
)
@pytest.mark.parametrize(
    ("fixture_filter", "lazy_filter", "expected"),
    [
        (".include(path='/api/success')", "", {"/api/success"}),
        (".include(path='/api/success')", ".include(path='/api/text')", {"/api/success", "/api/text"}),
        (".include(path_regex='success|text')", ".exclude(path='/api/text')", {"/api/success"}),
        (".exclude(path='/api/text')", ".include(path_regex='success|text')", {"/api/success"}),
        (".exclude(path='/api/text')", "", {"/api/success", "/api/write_only"}),
    ],
    ids=["include", "include-then-include", "include-then-exclude", "exclude-then-include", "exclude"],
)
def test_filters_of_fixture_schema_are_kept(ctx, testdir, config, fixture_filter, lazy_filter, expected):
    api = ctx.openapi.serve(basic.success_text_and_write_only())
    testdir.make_test(
        f"""
@pytest.fixture
def api_schema():
    config = schemathesis.Config.from_dict({config})
    return schemathesis.openapi.from_url("{api.schema_url}", config=config){fixture_filter}

lazy_schema = schemathesis.pytest.from_fixture("api_schema"){lazy_filter}

@lazy_schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_(case):
    case.call()
"""
    )
    seen = len(api.requests)
    testdir.runpytest().assert_outcomes(passed=1)
    assert {request.path for request in api.requests[seen:] if request.path.startswith("/api/")} == expected


def test_invalid_fixture(testdir):
    testdir.make_test(
        """
@pytest.fixture
def bad_schema():
    return 1

lazy_schema = schemathesis.pytest.from_fixture("bad_schema")

@lazy_schema.parametrize()
def test_(request, case):
    request.config.HYPOTHESIS_CASES += 1
"""
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines(
        [
            r"test_invalid_fixture.py::test_ FAILED",
            ".*ValueError: The given schema must be an instance of BaseSchema, got: <class 'int'>",
            r".*1 failed",
        ]
    )


@pytest.mark.parametrize("given", ["data=st.data()", "st.data()"])
def test_schema_given(testdir, given):
    testdir.make_test(
        f"""
from hypothesis.strategies._internal.core import DataObject

lazy_schema = schemathesis.pytest.from_fixture("simple_schema")
OPERATIONS = []

@lazy_schema.parametrize()
@lazy_schema.given({given})
def test_a(data, case):
    assert isinstance(data, DataObject)
    OPERATIONS.append(f"{{case.method}} {{case.path}}")

def teardown_module(module):
    assert OPERATIONS == ['GET /users', 'POST /users']
    """,
        paths={
            "/users": {
                "get": {},
                "post": {},
            }
        },
    )
    result = testdir.runpytest()
    # One top-level test with subtests.
    result.assert_outcomes(passed=1)


def test_schema_given_before_parametrize(testdir):
    # See GH-3320
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")


@lazy_schema.given(user_id=st.sampled_from([1, 2, 3]))
@lazy_schema.parametrize()
def test_user_id(case, user_id):
    pass
        """,
        paths={
            "/users/{user_id}": {
                "get": {
                    "parameters": [
                        {
                            "name": "user_id",
                            "in": "path",
                            "required": True,
                            "type": "integer",
                        }
                    ],
                }
            }
        },
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1)


def test_invalid_given_usage(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
@lazy_schema.given()
def test(case):
    pass
        """,
    )
    result = testdir.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines([".+given must be called with at least one argument"])


@pytest.mark.parametrize("settings", ["", "@settings(deadline=None)"])
def test_parametrized_fixture(ctx, testdir, settings):
    api = ctx.openapi.apps.success()
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")

@pytest.fixture(params=["a", "b"])
def parametrized_lazy_schema(request):
    return schema

lazy_schema = schemathesis.pytest.from_fixture("parametrized_lazy_schema")

@lazy_schema.parametrize()
{settings}
def test_(case):
    case.call()
""",
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=2)
    result.stdout.re_match_lines(
        [
            r"test_parametrized_fixture.py::test_\[a\]\[GET /users\] SUBPASSED +\[ 33%\]",
            r"test_parametrized_fixture.py::test_\[b\]\[GET /users\] SUBPASSED +\[ 75%\]",
        ]
    )


def test_generation_modes(testdir):
    testdir.make_test(
        """
@pytest.fixture()
def api_schema():
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.generation.update(modes=list(GenerationMode))
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
@settings(max_examples=1)
def test_(case):
    pass
""",
        paths={
            "/users": {
                "get": {
                    "parameters": [{"name": "key", "in": "query", "required": True, "type": "integer"}],
                },
            }
        },
    )
    testdir.makepyfile(
        conftest="""
from _pytest.config import hookimpl


@hookimpl(hookwrapper=True)
def pytest_terminal_summary(terminalreporter) -> None:
    reports = [
        report
        for report in terminalreporter.stats["passed"]
        if hasattr(report, "context")
    ]
    unique = {
        tuple(report.context.kwargs.items())
        for report in reports
    }
    # SubTest reports should contain unique kwargs
    assert len(unique) == len(reports) == 1
    yield
"""
    )
    result = testdir.runpytest("-v")
    # The outcome is not reported, so the test does not assert it.
    result.stdout.re_match_lines([r"test_generation_modes.py::test_\[GET /users\] SUBPASSED"])


def test_disabled_fuzzing_phase_leaves_only_examples(testdir):
    testdir.make_test(
        """
@pytest.fixture()
def api_schema():
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.phases.fuzzing.enabled = False
    schema.config.phases.coverage.enabled = False
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
@settings(max_examples=10)
def test_(case):
    assert case.query == {"key": 42}
""",
        paths={
            "/users": {
                "get": {
                    "parameters": [
                        {"name": "key", "in": "query", "required": True, "type": "integer", "x-example": 42}
                    ],
                },
            }
        },
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=1)
    result.stdout.re_match_lines(
        [r"test_disabled_fuzzing_phase_leaves_only_examples.py::test_\[GET /users\] SUBPASSED"]
    )


def test_error_on_no_matches(testdir):
    testdir.make_test(
        """
@pytest.fixture()
def api_schema():
    return schemathesis.openapi.from_dict(raw_schema)

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.include(operation_id=["does-not-exist"]).parametrize()
@settings(max_examples=1)
def test_(case):
    pass
""",
    )
    result = testdir.runpytest("-v")
    # Collection is over by then, so this is a failure rather than an error.
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines(
        [
            r"E *Failed: Test function test_error_on_no_matches.py::test_ does not "
            r"match any API operations and therefore has no effect"
        ]
    )


@pytest.mark.parametrize(
    "decorators",
    [
        """@schema.parametrize()
@pytest.mark.acceptance""",
        """@pytest.mark.acceptance
@schema.parametrize()""",
    ],
)
def test_marks_transfer(testdir, decorators):
    # See GH-1378
    testdir.make_test(
        f"""
@pytest.fixture
def web_app():
    1 / 0

schema = schemathesis.pytest.from_fixture("web_app")

{decorators}
def test_schema(case):
    1 / 0
    """
    )
    result = testdir.runpytest("-m", "not acceptance")
    result.assert_outcomes()


def test_skip_negative_without_parameters(testdir):
    # See GH-1463
    testdir.make_test(
        """
@pytest.fixture()
def api_schema():
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.generation.update(modes=[schemathesis.GenerationMode.NEGATIVE])
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
def test_(case):
    pass
""",
    )
    result = testdir.runpytest("-v", "-rs")
    result.stdout.re_match_lines([r".*Impossible to generate negative test cases.*"])


def test_hook_drops_every_value_after_failure(ctx, testdir):
    testdir.make_test(
        """
responses = []

@pytest.fixture
def api_schema():
    schema.config.generation.update(modes=[GenerationMode.NEGATIVE])
    schema.config.phases.coverage.enabled = False

    @schema.hook
    def map_query(context, query):
        return None if responses else query

    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
@settings(max_examples=5)
def test_(case):
    responses.append(case)
    raise AssertionError("Own assertion")
""",
        paths={"/items": {"get": {"parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"})]}}},
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*AssertionError: Own assertion*"])
    result.stdout.no_fnmatch_line("*Impossible to generate*")


def test_trimmed_output(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
def test_(case):
    1 / 0""",
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1, failed=1)
    stdout = result.stdout.str()
    # No internal Schemathesis frames.
    assert "def run_subtest" not in stdout


def test_multiple_failures(ctx, testdir):
    api = ctx.openapi.apps.multiple_failures()
    testdir.make_test(
        f"""
@pytest.fixture
def api_schema():
    schema = schemathesis.openapi.from_url('{api.schema_url}')
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
@settings(derandomize=True)
@seed(1)
def test_(case):
    case.call_and_validate()""",
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1, failed=1)
    stdout = result.stdout.str()
    assert "[500] Internal Server Error" in stdout
    # No internal Schemathesis frames.
    assert "def run_subtest" not in stdout


def test_flaky(ctx, testdir):
    api = ctx.openapi.apps.flaky()
    testdir.make_test(
        f"""
@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_url('{api.schema_url}')

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
def test_(case):
    case.call_and_validate()""",
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1, failed=1)
    stdout = result.stdout.str()
    assert "[500] Internal Server Error" in stdout
    # No internal Schemathesis frames.
    assert "def run_subtest" not in stdout
    assert "def collecting_wrapper" not in stdout
    assert "def __flaky" not in stdout


@pytest.mark.parametrize("value", [True, False])
def test_output_sanitization(ctx, testdir, value):
    api = ctx.openapi.apps.failure()
    auth = "secret-auth"
    testdir.make_test(
        f"""
@pytest.fixture
def api_schema():
    schema = schemathesis.openapi.from_url('{api.schema_url}')
    schema.config.output.sanitization.enabled = {value}
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
def test_(case):
    case.call_and_validate(headers={{'Authorization': '{auth}'}})""",
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1, failed=1)
    if value:
        expected = rf"curl -X GET -H 'Authorization: [Filtered]' {api.base_url}/api/failure"
    else:
        expected = rf"curl -X GET -H 'Authorization: {auth}' {api.base_url}/api/failure"
    result.stdout.re_match_lines([".+ Reproduce with:"])
    assert expected in result.stdout.str()


def test_rate_limit(ctx, testdir):
    api = ctx.openapi.apps.success()
    testdir.make_test(
        f"""
@pytest.fixture
def api_schema():
    schema = schemathesis.openapi.from_url('{api.schema_url}')
    schema.config.update(rate_limit="1/s")
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
def test_(case):
    limiter = case.operation.schema.config.rate_limit
    assert limiter.bucket_factory.bucket.rates[0].limit == 1
    assert limiter.bucket_factory.bucket.rates[0].interval == 1000
""",
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1)


def test_parameter_overrides(ctx, testdir):
    api = ctx.openapi.apps.path_variable_and_custom_format()
    testdir.make_test(
        f"""
@pytest.fixture
def api_schema():
    schema = schemathesis.openapi.from_url('{api.schema_url}')
    schema.config.update(parameters={{"key": "foo", "id": "bar"}})
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.include(path_regex="path_variable|custom_format").parametrize()
def test(case):
    if not hasattr(case.meta.phase.data, "description"):
        if "key" in case.operation.path_parameters:
            assert case.path_parameters["key"] == "foo"
            assert "id" not in (case.query or {{}}), "`id` is present"
        if "id" in case.operation.query:
            assert case.query["id"] == "bar"
            assert "key" not in (case.path_parameters or {{}}), "`key` is present"
"""
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1)


def test_async_fixture(ctx, testdir):
    api = ctx.openapi.apps.success_and_failure()
    testdir.make_test(
        f"""
import pytest_asyncio
import schemathesis


@pytest_asyncio.fixture
async def lazy_schema():
    return schemathesis.openapi.from_url('{api.schema_url}')


schema = schemathesis.pytest.from_fixture("lazy_schema")


@schema.parametrize()
async def test_pass(case):
    pass


@schema.parametrize()
async def test_fail(case):
    1 / 0
            """
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=2, failed=2)


def test_phases_from_config(testdir):
    testdir.makefile(
        ".toml",
        schemathesis="""
[phases.examples]
enabled = false

[phases.coverage]
enabled = false
""",
    )

    testdir.make_test(
        """
import pytest
import schemathesis

@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_dict({
        "openapi": "3.0.0",
        "paths": {
            "/users": {
                "get": {
                    "responses": {"200": {"description": "OK"}}
                }
            }
        }
    })

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
def test_api(case):
    assert case.meta.phase.name == "fuzzing"
"""
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1)


def test_hypothesis_settings_from_config(testdir):
    testdir.makefile(
        ".toml",
        schemathesis="""
[[operations]]
include-path = "/users"

[operations.generation]
max-examples = 5

[phases.examples]
enabled = false

[phases.coverage]
enabled = false
""",
    )

    testdir.make_test(
        """
import pytest
import schemathesis

@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_dict({
        "openapi": "3.0.0",
        "paths": {
            "/users": {
                "get": {
                    "parameters": [
                        {"name": "id", "in": "query", "schema": {"type": "integer"}}
                    ],
                    "responses": {"200": {"description": "OK"}}
                }
            }
        }
    })

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

call_count = 0

@lazy_schema.parametrize()
def test_api(case):
    global call_count
    call_count += 1
    print(f"Call count: {call_count}")
"""
    )
    result = testdir.runpytest("-s")
    result.assert_outcomes(passed=1)
    counts = re.findall(r"Call count: (\d+)", result.stdout.str())
    max_count = int(counts[-1])
    assert max_count <= 10, f"Expected max_examples=5 to limit calls to ~5, but got {max_count}"


def test_lazy_fixture_with_test_class(testdir):
    testdir.make_test(
        """
import pytest
import schemathesis

@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_dict({
        "openapi": "3.0.0",
        "paths": {
            "/users": {
                "get": {
                    "responses": {"200": {"description": "OK"}}
                }
            }
        }
    })

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

class TestAPI:
    @lazy_schema.parametrize()
    def test_users(self, case):
        assert case.operation.path == "/users"
"""
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=1)


def test_checks_available_with_from_fixture(tmp_path):
    # A subprocess avoids modules this test session already loaded.
    test_file = tmp_path / "test_isolated.py"
    test_file.write_text("""
import pytest
import schemathesis
from hypothesis import settings, Phase

@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_dict({
        "openapi": "3.0.0",
        "paths": {
            "/users": {
                "get": {
                    "responses": {"200": {"description": "OK"}}
                }
            }
        }
    })

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_checks_are_loaded(case):
    _ = schemathesis.checks.status_code_conformance
""")

    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(test_file), "-v", "-p", "no:cacheprovider"],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        check=False,
    )

    assert result.returncode == 0, f"Test failed:\n{result.stdout}\n{result.stderr}"


def test_operations_disabled_via_config_with_from_fixture(testdir):
    testdir.makefile(
        ".toml",
        schemathesis="""
[[operations]]
include-name = "POST /users"
enabled = false
""",
    )

    testdir.make_test(
        """
import pytest
import schemathesis

@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_dict({
        "openapi": "3.0.0",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": {
            "/users": {
                "get": {
                    "responses": {"200": {"description": "OK"}}
                },
                "post": {
                    "responses": {"200": {"description": "OK"}}
                }
            },
            "/products": {
                "get": {
                    "responses": {"200": {"description": "OK"}}
                }
            }
        }
    })

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
def test_api(case):
    pass
"""
    )

    result = testdir.runpytest("-v")

    # One passing test with two subtests.
    result.assert_outcomes(passed=1)

    assert "POST /users" not in result.stdout.str()
    assert "GET /users" in result.stdout.str()
    assert "GET /products" in result.stdout.str()


_NO_MATCHES_PREAMBLE = """
import pytest
import schemathesis
from hypothesis import settings, Phase

@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_dict({
        "openapi": "3.0.0",
        "paths": {
            "/users": {"get": {"responses": {"200": {"description": "OK"}}}},
            "/admin": {"get": {"responses": {"200": {"description": "OK"}}}},
        }
    })
"""


def test_no_false_no_matches_on_repeated_runs_with_config(testdir):
    # With one operation disabled, repeated runs and every test sharing the lazy schema still match the rest.
    testdir.makefile(
        ".toml",
        schemathesis="""
[[operations]]
include-name = "GET /admin"
enabled = false
""",
    )
    testdir.makepyfile(
        _NO_MATCHES_PREAMBLE
        + """
lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api_first(case):
    pass

@lazy_schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api_second(case):
    pass
"""
    )

    testdir.runpytest("--tb=short")  # populate caches
    result = testdir.runpytest("--tb=short")
    assert "does not match any API operations" not in result.stdout.str()
    result.assert_outcomes(passed=2)


def test_no_false_no_matches_on_repeated_runs_with_exclude(testdir):
    # See GH-3572
    testdir.makepyfile(
        _NO_MATCHES_PREAMBLE
        + """
lazy_schema = schemathesis.pytest.from_fixture("api_schema").exclude(path="/admin")

@lazy_schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    pass
"""
    )

    testdir.runpytest("--tb=short")  # populate caches
    result = testdir.runpytest("--tb=short")
    assert "does not match any API operations" not in result.stdout.str()
    result.assert_outcomes(passed=1)


def test_config_disabled_all_operations_with_from_fixture(testdir):
    testdir.makefile(
        ".toml",
        schemathesis="""
[[operations]]
include-name = "GET /users"
enabled = false
""",
    )
    testdir.makepyfile("""
import pytest
import schemathesis

@pytest.fixture
def api_schema():
    return schemathesis.openapi.from_dict({
        "openapi": "3.0.0",
        "paths": {"/users": {"get": {"responses": {"200": {"description": "OK"}}}}}
    })

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
def test_api(case):
    pass
""")

    result = testdir.runpytest("--tb=short")
    assert "does not match any API operations" in result.stdout.str()
    result.assert_outcomes(failed=1)


def test_hypothesis_settings_database_from_profile_lazy(testdir):
    testdir.make_test(
        """
import os
import tempfile
from hypothesis import settings as hyp_settings, database

# Create a custom database in a temporary directory inside the test's own directory
custom_db_path = tempfile.mkdtemp(dir=os.getcwd())
custom_db = database.DirectoryBasedExampleDatabase(custom_db_path)

# Register and load the profile (derandomize=False is required when using a database)
hyp_settings.register_profile("custom_db_profile", database=custom_db, derandomize=False)
hyp_settings.load_profile("custom_db_profile")

lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
@hyp_settings(max_examples=1)
def test_(case):
    # hypothesis.settings() returns the loaded profile, which has our custom db
    import hypothesis
    current_settings = hypothesis.settings()
    assert current_settings.database is not None, "Database should not be None"
    assert str(current_settings.database.path) == custom_db_path, (
        f"Expected database path {custom_db_path}, got {current_settings.database.path}"
    )
""",
    )
    result = testdir.runpytest("-v", "-s")
    result.assert_outcomes(passed=1)


def test_hypothesis_settings_decorator_database_lazy(testdir):
    testdir.make_test(
        """
import os
import tempfile
from hypothesis import settings as hyp_settings, database

# Create a custom database in a temporary directory inside the test's own directory
custom_db_path = tempfile.mkdtemp(dir=os.getcwd())
custom_db = database.DirectoryBasedExampleDatabase(custom_db_path)

lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
@hyp_settings(max_examples=1, database=custom_db, derandomize=False)
def test_(case):
    import hypothesis
    current_settings = hypothesis.settings()
    assert current_settings.database is not None, "Database should not be None"
    assert str(current_settings.database.path) == custom_db_path, (
        f"Expected database path {custom_db_path}, got {current_settings.database.path}"
    )
""",
    )
    result = testdir.runpytest("-v", "-s")
    result.assert_outcomes(passed=1)


def test_without_capture_plugin(testdir):
    testdir.make_test(
        """
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
def test_api(case):
    pass
"""
    )
    result = testdir.runpytest("-v", "-p", "no:capture")
    result.assert_outcomes(passed=1)
    result.stdout.re_match_lines([r"test_without_capture_plugin.py::test_api PASSED"])
