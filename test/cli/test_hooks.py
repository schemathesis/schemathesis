import _thread
import re
import threading
import time
from collections import Counter
from itertools import groupby

import pytest
from _pytest.main import ExitCode
from flask import jsonify, request

from test.apps.catalog.openapi import basic, users


@pytest.mark.parametrize(
    ("option", "value", "expected"),
    [
        ("auth", ("hook", "called"), ("Basic aG9vazpjYWxsZWQ=", None, "", "configured")),
        ("headers", {"Authorization": "Bearer hook"}, ("Bearer hook", None, "", "configured")),
        ("headers", {"x-run": "hook"}, (None, None, "", "hook")),
        ("cookies", {"session": "hook"}, (None, "session=hook", "", "configured")),
        ("params", {"mode": "hook"}, (None, None, "mode=hook", "configured")),
    ],
    ids=["auth", "headers", "headers-replace-configured", "cookies", "params"],
)
def test_before_call_sets_request_options(ctx, cli, option, value, expected):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook
def before_call(context, case, kwargs):
    kwargs[{option!r}] = {value!r}
        """
    )
    result = cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", "-H", "X-Run: configured", hooks=module)
    assert result.exit_code == ExitCode.OK, result.stdout
    assert {
        (
            request.headers.get("Authorization"),
            request.headers.get("Cookie"),
            request.raw_query,
            request.headers.get("X-Run"),
        )
        for request in api.requests
        if request.path == "/api/success"
    } == {expected}


@pytest.mark.parametrize("phase", ["fuzzing", "coverage"])
@pytest.mark.parametrize(
    ("hook", "expected"),
    [
        ("def before_call(context, case, kwargs):\n    case.headers['x-run'] = 'hook'", "hook"),
        ("def map_case(context, case):\n    case.headers['x-run'] = 'hook'\n    return case", "hook"),
        ("def before_call(context, case, kwargs):\n    case.headers.pop('X-Run', None)", None),
        ("def before_call(context, case, kwargs):\n    case.headers['X-Other'] = 'hook'", "configured"),
    ],
    ids=["before_call", "map_case", "removed", "another-header"],
)
def test_hook_changes_configured_header(ctx, cli, phase, hook, expected):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(f"@schemathesis.hook\n{hook}\n")
    cli.run(api.schema_url, f"--phases={phase}", "--max-examples=1", "-H", "X-Run: configured", hooks=module)
    assert {request.headers.get("X-Run") for request in api.requests if request.path == "/api/success"} == {expected}


@pytest.mark.parametrize(
    "hook",
    [
        "map_headers(context, headers):\n    return {**(headers or {}), 'x-run': 'hook'}",
        "flatmap_headers(context, headers):\n    return st.just({**(headers or {}), 'x-run': 'hook'})",
        "before_generate_headers(context, strategy):\n    return st.just({'x-run': 'hook'})",
        "flatmap_case(context, case):\n    case.headers['x-run'] = 'hook'\n    return st.just(case)",
    ],
    ids=["map_headers", "flatmap_headers", "before_generate_headers", "flatmap_case"],
)
def test_data_generation_hook_changes_configured_header(ctx, cli, hook):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(f"from hypothesis import strategies as st\n\n@schemathesis.hook\ndef {hook}\n")
    cli.run(
        api.schema_url,
        "--phases=fuzzing",
        "--max-examples=3",
        "-H",
        "X-Run: configured",
        "-H",
        "X-Kept: configured",
        hooks=module,
    )
    assert {
        (request.headers["X-Run"], request.headers["X-Kept"])
        for request in api.requests
        if request.path == "/api/success"
    } == {("hook", "configured")}


def test_checks_use_header_set_by_hook_over_configured_one(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("header", "X-Mode", {"type": "string", "enum": ["fast"]})],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({}), 200 if request.headers.get("X-Mode") == "fast" else 400

    module = ctx.write_pymodule(
        """
@schemathesis.hook
def before_call(context, case, kwargs):
    case.headers["X-Mode"] = "slow"
"""
    )
    result = cli.run_openapi_app(
        app,
        "--phases=coverage",
        "--mode=negative",
        "--checks=negative_data_rejection",
        "-H",
        "X-Mode: fast",
        hooks=module,
    )
    assert result.exit_code == ExitCode.OK, result.stdout


@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
@pytest.mark.snapshot(replace_phase_statistic=True)
def test_before_call_system_exit(ctx, cli, snapshot_cli, phase):
    api = ctx.openapi.apps.users_crud()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def before_call(context, case, kwargs):
    raise SystemExit(1)
        """
    )
    assert cli.run(api.schema_url, f"--phases={phase}", "--max-examples=1", hooks=module) == snapshot_cli


# An error on the first call only does not repeat when Hypothesis replays the scenario.
@pytest.mark.parametrize("errors", ["repeat(True)", "chain([True], repeat(False))"], ids=["every-call", "first-call"])
@pytest.mark.snapshot(replace_phase_statistic=True)
def test_before_call_error_in_stateful_phase(ctx, cli, snapshot_cli, errors):
    api = ctx.openapi.apps.users_crud()
    module = ctx.write_pymodule(
        f"""
from itertools import chain, repeat

errors = {errors}

@schemathesis.hook
def before_call(context, case, kwargs):
    if next(errors):
        raise ValueError("boom")
        """
    )
    assert (
        cli.run(
            api.schema_url, "--phases=stateful", "--max-examples=1", "--checks=content_type_conformance", hooks=module
        )
        == snapshot_cli
    )


# A delay on the first call only does not repeat when Hypothesis replays the test case.
@pytest.mark.parametrize("delays", ["repeat(0.15)", "chain([0.15], repeat(0))"], ids=["every-call", "first-call"])
def test_hypothesis_deadline_from_hooks_is_reported(ctx, cli, delays):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        f"""
import time
from itertools import chain, repeat
import hypothesis

hypothesis.settings.register_profile("tight", deadline=50)
hypothesis.settings.load_profile("tight")
delays = {delays}

@schemathesis.hook
def before_call(context, case, kwargs):
    time.sleep(next(delays))
"""
    )
    result = cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=2", hooks=module)
    assert re.search(
        r"Test running time is too slow! It took .+ms, which exceeds the deadline of 50\.00ms", result.stdout
    )


@pytest.mark.parametrize("max_examples", [3, 30])
def test_max_examples_option_wins_over_profile_from_hooks(ctx, cli, max_examples):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({})

    module = ctx.write_pymodule(
        """
import hypothesis

hypothesis.settings.register_profile("large", max_examples=150)
hypothesis.settings.load_profile("large")
"""
    )
    result = cli.run_openapi_app(
        app,
        "--phases=fuzzing",
        "--mode=positive",
        f"--max-examples={max_examples}",
        hooks=module,
    )
    assert f"{max_examples} generated" in result.stdout


@pytest.mark.parametrize("delays", ["repeat(0.15)", "chain([0.15], repeat(0))"], ids=["every-call", "first-call"])
def test_hypothesis_deadline_next_to_check_failure(ctx, cli, delays):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )

    # Accepts invalid `limit` values
    @app.route("/items")
    def items():
        return jsonify([])

    module = ctx.write_pymodule(
        f"""
import time
from itertools import chain, repeat
import hypothesis

hypothesis.settings.register_profile("tight", deadline=50)
hypothesis.settings.load_profile("tight")
delays = {delays}

@schemathesis.hook
def before_call(context, case, kwargs):
    time.sleep(next(delays))
"""
    )
    result = cli.run_openapi_app(
        app, "--phases=fuzzing", "--max-examples=10", "--generation-deterministic", hooks=module
    )
    assert "Test running time is too slow!" in result.stdout
    assert "Schema-violating request accepted" in result.stdout
    assert "1 failure, 1 error in" in result.stdout
    assert "Traceback" not in result.stdout


ACCOUNT_ID = 937418265


# Hypothesis draws literals from local modules, such as hooks files; no other literal it favors fits this range.
def test_hooks_module_literals_stay_out_of_generated_data(ctx, cli):
    fields = [f"field_{index}" for index in range(20)]
    integer = {"type": "integer", "minimum": 900000000, "maximum": 999999990}
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": dict.fromkeys(fields, integer),
                            "required": fields,
                            "additionalProperties": False,
                        }
                    ),
                }
            }
        }
    )
    received = []

    @app.route("/items", methods=["POST"])
    def items():
        received.extend(request.json.values())
        return jsonify({})

    module = ctx.write_pymodule(f"ACCOUNT_ID = {ACCOUNT_ID}", filename="account_hooks")
    cli.run_openapi_app(
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "--max-examples=10",
        "--seed=1",
        hooks=module,
    )
    assert len(received) == 200
    assert [value for value in received if value == ACCOUNT_ID] == []


def test_stateful_run_with_default_profile_settings(ctx, cli):
    api = ctx.openapi.apps.stateful_users()
    module = ctx.write_pymodule(
        """
from hypothesis import Phase, settings

settings.register_profile(
    "default", deadline=None, phases=[phase for phase in Phase if phase not in (Phase.explain, Phase.reuse)]
)
settings.load_profile("default")
"""
    )
    result = cli.run(api.schema_url, "--phases=stateful", "--mode=positive", "--max-examples=3", hooks=module)
    assert result.exit_code == ExitCode.OK, result.stdout


def test_hook_execution_error(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    # When a hook raises an exception during schema initialization
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def before_init_operation(context, operation):
    raise AttributeError("test hook error")
        """
    )
    # Then it should be reported as a hook error, not a schema error
    assert cli.run(api.schema_url, hooks=module) == snapshot_cli


@pytest.mark.parametrize("invalid_schema", [{"pattern": "["}, {"minLength": "x"}], ids=["regex", "non-regex"])
@pytest.mark.snapshot(replace_traceback=True)
def test_before_generate_case_validation_error(ctx, cli, snapshot_cli, invalid_schema):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        f"""
import jsonschema_rs

@schemathesis.hook
def before_generate_case(context, strategy):
    jsonschema_rs.Draft202012Validator({invalid_schema!r})
    return strategy
"""
    )
    assert cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", hooks=module) == snapshot_cli


def test_hooks_file_path(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    # When SCHEMATHESIS_HOOKS points to an absolute file path named like a standard library module it imports
    hooks_file = tmp_path / "dataclasses.py"
    hooks_file.write_text("""
from __future__ import annotations
from dataclasses import dataclass
import schemathesis

@dataclass
class Divisor:
    value: int

@schemathesis.hook
def before_call(context, case, **kwargs):
    1 / Divisor(0).value
""")
    result = cli.run(api.schema_url, env={"SCHEMATHESIS_HOOKS": str(hooks_file)})
    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout
    assert "division by zero" in result.stdout


@pytest.mark.parametrize(
    ("factory", "phases", "prefix"),
    [(basic.success, "coverage,fuzzing", "/api/"), (users.crud, "stateful", "/users")],
    ids=["coverage-fuzzing", "stateful"],
)
def test_hooks_file_path_runs_once_per_call(ctx, cli, tmp_path, factory, phases, prefix):
    api = ctx.openapi.serve(factory())
    calls = tmp_path / "calls.txt"
    hooks_file = tmp_path / "counting_hooks.py"
    hooks_file.write_text(f"""
import schemathesis

def record(line):
    with open({str(calls)!r}, "a") as fd:
        fd.write(line + "\\n")

@schemathesis.hook
def before_call(context, case, **kwargs):
    record("before_call")

@schemathesis.hook
def after_validate(context, case, response, results):
    record(f"after_validate {{[(result.name, result.status.name) for result in results]}}")
""")
    result = cli.run(
        api.schema_url,
        f"--phases={phases}",
        "--max-examples=3",
        "--checks=not_a_server_error",
        env={"SCHEMATHESIS_HOOKS": str(hooks_file)},
    )
    api_calls = [request for request in api.requests if request.path.startswith(prefix)]
    hook_calls = Counter(calls.read_text().splitlines())
    # The stateful app has a planted server error that a short run finds only on some runs.
    failed = hook_calls.pop("after_validate [('not_a_server_error', 'FAILURE')]", 0)
    assert hook_calls == {
        "before_call": len(api_calls),
        "after_validate [('not_a_server_error', 'SUCCESS')]": len(api_calls) - failed,
    }
    assert result.exit_code == (ExitCode.TESTS_FAILED if failed else ExitCode.OK), result.stdout


def test_env_hooks_extend_cli_when_config_sets_hooks(ctx, cli):
    api = ctx.openapi.apps.success()
    env_hooks = ctx.write_pymodule(
        """
from schemathesis import cli, engine

cli.add_group("Env group").add_option("--env-flag", type=int)


@cli.handler()
class EnvHandler(cli.EventHandler):
    def __init__(self, *args, **params):
        self.value = params["env_flag"]

    def handle_event(self, ctx, event) -> None:
        if isinstance(event, engine.events.EngineFinished):
            ctx.add_summary_line(f"Env flag: {self.value}")
""",
        filename="env_hooks",
    )
    config_hooks = ctx.write_pymodule(
        """
@schemathesis.hook
def before_call(context, case, **kwargs):
    note("Config hook called")
""",
        filename="config_hooks",
    )
    result = cli.run(
        api.schema_url,
        "--phases=fuzzing",
        "--max-examples=1",
        "--env-flag=7",
        config={"hooks": config_hooks},
        hooks=env_hooks,
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    assert "Env flag: 7" in result.stdout
    assert "Config hook called" in result.stdout


def test_hooks_file_path_unloadable(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    # When SCHEMATHESIS_HOOKS points to a file path with an unknown extension
    # that Python cannot determine a loader for (spec is None)
    hooks_file = tmp_path / "my_hooks.xyz"
    hooks_file.write_text("# hooks")
    result = cli.run(api.schema_url, env={"SCHEMATHESIS_HOOKS": str(hooks_file)})
    assert result.exit_code == 2, result.stdout
    assert "Unable to load Schemathesis hooks" in result.stdout
    assert "Cannot load hooks from:" in result.stdout


def test_filter_case_rejects_all(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    # When the `filter_case` hook rejects all generated test cases
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def filter_case(context, case):
    return False
"""
    )
    # Then it should be reported as a hook error, not a schema error
    assert cli.run(api.schema_url, "--max-examples=10", hooks=module) == snapshot_cli


def test_hook_drops_every_value_after_failure(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"})]}}}
    )

    @app.route("/items")
    def items():
        return jsonify({}), 500

    module = ctx.write_pymodule(
        """
responses = []

@schemathesis.hook
def after_call(context, case, response):
    responses.append(response)

@schemathesis.hook
def map_query(context, query):
    return None if responses else query
"""
    )
    assert (
        cli.run_openapi_app(
            app,
            "--phases=fuzzing",
            "--mode=negative",
            "--checks=not_a_server_error",
            "--max-examples=5",
            "--seed=1",
            hooks=module,
        )
        == snapshot_cli
    )


def test_filter_failure_drops_a_failure(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.failure()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def filter_failure(context, failure, case, response):
    return response.status_code != 500
"""
    )
    # `--max-failures=1` would cut the run short if a dropped failure still spent the budget.
    assert (
        cli.run(
            api.schema_url,
            "-c",
            "not_a_server_error",
            "--max-examples=5",
            "--max-failures=1",
            "--phases=fuzzing",
            hooks=module,
        )
        == snapshot_cli
    )


def test_filter_failure_is_summarized_in_fuzz(ctx, cli, tmp_path):
    api = ctx.openapi.apps.failure()
    calls = tmp_path / "calls.txt"
    module = ctx.write_pymodule(
        f"""
def record(line):
    with open({str(calls)!r}, "a") as fd:
        fd.write(line + "\\n")

@schemathesis.hook
def filter_failure(context, failure, case, response):
    record("filter_failure")
    return response.status_code != 500

@schemathesis.hook
def after_validate(context, case, response, results):
    record(f"after_validate {{[(result.name, result.status.name) for result in results]}}")
"""
    )

    result = cli.main("fuzz", api.schema_url, "-c", "not_a_server_error", "--max-time=30", hooks=module)

    filtered = re.search(r"Filtered: (\d+)", result.stdout)
    assert filtered is not None, result.stdout
    # Every failure is dropped, so the check passes on each response.
    assert Counter(calls.read_text().splitlines()) == {
        "filter_failure": int(filtered.group(1)),
        "after_validate [('not_a_server_error', 'SUCCESS')]": int(filtered.group(1)),
    }


def test_filter_failure_keeps_what_it_does_not_reject(ctx, cli):
    api = ctx.openapi.apps.failure()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def filter_failure(context, failure, case, response):
    return response.status_code != 503
"""
    )
    result = cli.run(api.schema_url, "-c", "not_a_server_error", "--max-examples=1", hooks=module)
    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout


def test_filter_failure_hook_error_is_reported(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.failure()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def filter_failure(context, failure, case, response):
    raise AttributeError("test hook error")
"""
    )
    assert cli.run(api.schema_url, "-c", "not_a_server_error", "--max-examples=1", hooks=module) == snapshot_cli


@pytest.mark.parametrize(
    ("target", "expected"),
    [("GET /api/failure", ExitCode.OK), ("GET /api/elsewhere", ExitCode.TESTS_FAILED)],
    ids=["applies", "does-not-apply"],
)
def test_filter_failure_respects_hook_filters(ctx, cli, target, expected):
    api = ctx.openapi.apps.failure()
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook.apply_to(name="{target}")
def filter_failure(context, failure, case, response):
    return False
"""
    )
    result = cli.run(api.schema_url, "-c", "not_a_server_error", "--max-examples=1", hooks=module)
    assert result.exit_code == expected, result.stdout


@pytest.mark.parametrize(
    "filter_call",
    ['apply_to(name="GET /api/success")', 'skip_for(name="GET /api/failure")'],
    ids=["apply_to", "skip_for"],
)
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_named_hook_respects_filters(ctx, cli, snapshot_cli, filter_call):
    api = ctx.openapi.apps.success_and_failure()
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook("before_call").{filter_call}
def reject_call(context, case, kwargs):
    raise ValueError(f"Called for {{case.operation.label}}")
"""
    )
    assert cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", hooks=module) == snapshot_cli


@pytest.mark.parametrize("command", ["run", "fuzz"])
@pytest.mark.parametrize(
    "hook",
    ["before_load_schema(context, raw_schema)", "after_load_schema(context, schema)"],
    ids=["before_load_schema", "after_load_schema"],
)
def test_load_schema_hook_error(ctx, cli, snapshot_cli, command, hook):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook
def {hook}:
    raise ValueError("boom")
"""
    )
    assert cli.main(command, api.schema_url, hooks=module) == snapshot_cli


LIFECYCLE_HOOKS = """
import requests

@schemathesis.hook
def setup(context, schema):
    requests.post(f"{schema.get_base_url()}/lifecycle", data="setup")

@schemathesis.hook
def teardown(context, schema):
    requests.post(f"{schema.get_base_url()}/lifecycle", data="teardown")
"""


def _lifecycle_app(ctx, calls, *, interrupt=False):
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}})

    @app.route("/items")
    def items():
        if interrupt and "test" not in calls:
            _thread.interrupt_main()
        calls.append("test")
        return jsonify([])

    @app.route("/lifecycle", methods=["POST"])
    def lifecycle():
        calls.append(request.get_data(as_text=True))
        return ""

    return app


# Fuzzing completes once the only operation runs out of inputs; slow runners must not hit the time limit first.
@pytest.mark.parametrize("args", [("run", "--max-examples=1"), ("fuzz", "--max-time=30")], ids=["run", "fuzz"])
def test_setup_and_teardown_hooks_wrap_testing(ctx, cli, args):
    calls = []
    url = ctx.openapi.serve(_lifecycle_app(ctx, calls)).schema_url
    cli.main(args[0], url, args[1], hooks=ctx.write_pymodule(LIFECYCLE_HOOKS))
    assert [call for call, _ in groupby(calls)] == ["setup", "test", "teardown"]


def test_teardown_hook_runs_after_interrupt(ctx, cli):
    calls = []
    result = cli.run_openapi_app(
        _lifecycle_app(ctx, calls, interrupt=True), "--max-examples=1", hooks=ctx.write_pymodule(LIFECYCLE_HOOKS)
    )
    assert (result.exit_code, [call for call, _ in groupby(calls)]) == (130, ["setup", "test", "teardown"])


# Fuzzing completes once the only operation runs out of inputs; slow runners must not hit the time limit first.
@pytest.mark.parametrize("args", [("run", "--max-examples=1"), ("fuzz", "--max-time=30")], ids=["run", "fuzz"])
def test_setup_and_teardown_hook_errors(ctx, cli, snapshot_cli, args):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def setup(context, schema):
    raise ValueError("setup failed")

@schemathesis.hook
def teardown(context, schema):
    raise ValueError("teardown failed")
"""
    )
    assert cli.main(args[0], api.schema_url, args[1], hooks=module) == snapshot_cli


# `st fuzz` tests at least one scenario even when no time is left, `st run` tests nothing.
@pytest.mark.parametrize(
    ("command", "max_time", "expected"),
    [("run", 1, ["teardown"]), ("fuzz", 1, ["setup", "test", "teardown"]), ("fuzz", 0, ["setup", "test", "teardown"])],
    ids=["run", "fuzz", "fuzz-before-probing"],
)
def test_setup_hook_runs_only_before_tests_when_time_runs_out(ctx, cli, command, max_time, expected):
    calls = []
    app = _lifecycle_app(ctx, calls)

    @app.route("/")
    def root():
        time.sleep(1)
        return ""

    url = ctx.openapi.serve(app).schema_url
    cli.main(command, url, f"--max-time={max_time}", hooks=ctx.write_pymodule(LIFECYCLE_HOOKS))
    assert [call for call, _ in groupby(calls)] == expected


# Cleanup must not be cut short: it runs after the limit and takes as long as it needs.
@pytest.mark.parametrize(
    ("command", "call", "expected"),
    [
        (("run", "--phases=fuzzing"), "call()", ["setup", "teardown"]),
        (("run", "--phases=fuzzing"), "call_and_validate(checks=[resend])", ["setup", "setup", "teardown"]),
        (("fuzz",), "call()", ["setup", "teardown"]),
    ],
    ids=["call", "check", "fuzz"],
)
def test_max_time_cuts_hanging_call_in_setup_hook_but_not_in_teardown(
    ctx, cli, snapshot_cli, command, call, expected, run_clock
):
    calls = []
    release = threading.Event()
    app = _lifecycle_app(ctx, calls)

    @app.before_request
    def hang():
        if request.args.get("from") == "setup":
            calls.append("setup")
            if calls == expected[:-1]:
                release.wait(timeout=5)
                run_clock.advance_to(2)
            return ""
        if request.args.get("from") == "teardown":
            calls.append("teardown")
            return ""
        return None

    module = ctx.write_pymodule(
        f"""
def resend(context, response, case):
    context.send(case)

@schemathesis.hook
def setup(context, schema):
    schema["/items"]["GET"].Case(query={{"from": "setup"}}).{call}

@schemathesis.hook
def teardown(context, schema):
    schema["/items"]["GET"].Case(query={{"from": "teardown"}}).call()
"""
    )
    subcommand, *args = command
    url = ctx.openapi.serve(app).schema_url
    try:
        result = cli.main(subcommand, url, *args, "--max-time=2", "--request-timeout=30", hooks=module)
    finally:
        release.set()
    assert calls == expected
    assert result == snapshot_cli


@pytest.mark.parametrize(
    "command",
    [("run", "--phases=fuzzing"), ("run", "--phases=stateful"), ("fuzz", "--workers=1")],
    ids=["fuzzing", "stateful", "fuzz"],
)
def test_max_time_cuts_hanging_call_in_generation_hook(ctx, cli, snapshot_cli, command, run_clock):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "operationId": "getItems",
                    "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK", "links": {"Again": {"operationId": "getItems"}}}},
                }
            },
            "/names": {"get": {}},
        }
    )
    release = threading.Event()
    received = []

    @app.route("/items")
    def items():
        received.append(request.path)
        return jsonify([])

    @app.route("/names")
    def names():
        received.append(request.path)
        release.wait(timeout=5)
        run_clock.advance_to(2)
        return jsonify([])

    module = ctx.write_pymodule(
        """
@schemathesis.hook
def before_generate_case(context, strategy):
    context.operation.schema["/names"]["GET"].Case().call()
    return strategy
"""
    )
    subcommand, *args = command
    url = ctx.openapi.serve(app).schema_url
    try:
        result = cli.main(
            subcommand,
            url,
            *args,
            "--include-path=/items",
            "--max-time=2",
            "--request-timeout=30",
            hooks=module,
        )
    finally:
        release.set()
    assert received == ["/names"]
    assert result == snapshot_cli


def test_teardown_hook_interrupt(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def teardown(context, schema):
    raise KeyboardInterrupt
"""
    )
    assert cli.run(api.schema_url, "--max-examples=1", hooks=module) == snapshot_cli


def test_teardown_hooks_run_last_registered_first_past_failures(ctx, cli):
    calls = []
    app = _lifecycle_app(ctx, calls)
    module = ctx.write_pymodule(
        """
import requests

@schemathesis.hook("teardown")
def first(context, schema):
    requests.post(f"{schema.get_base_url()}/lifecycle", data="first")

@schemathesis.hook("teardown")
def second(context, schema):
    requests.post(f"{schema.get_base_url()}/lifecycle", data="second")
    raise ValueError("second failed")
"""
    )
    result = cli.run_openapi_app(app, "--max-examples=1", hooks=module)
    assert (result.exit_code, calls[-2:]) == (ExitCode.TESTS_FAILED, ["second", "first"])


@pytest.mark.parametrize(
    ("error_type", "args"),
    [
        ("conflict", ["-c positive_data_acceptance", "--phases=fuzzing"]),
        ("conflict", ["-c not_a_server_error", "--phases=fuzzing"]),
        ("conflict", ["-c not_a_server_error", "--phases=coverage,fuzzing", "--generation-unique-inputs"]),
        ("reference_not_found", ["-c not_a_server_error", "--phases=fuzzing"]),
        ("validation", ["-c not_a_server_error", "--phases=fuzzing"]),
    ],
    ids=[
        "conflict-accepted",
        "conflict-no-mismatch-warning",
        "repeated-conflict-no-mismatch-warning",
        "unreachable-no-mismatch-warning",
        "validation-mismatch-warning",
    ],
)
def test_classify_call_outcome_reads_body(ctx, cli, snapshot_cli, error_type, args):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}),
                    "responses": {"201": {"description": "Created"}, "400": {"description": "Refused"}},
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"type": error_type, "message": "Name is already taken"}), 400

    module = ctx.write_pymodule(
        """
@schemathesis.hook
def classify_call_outcome(context, case, response):
    if response.status_code != 400:
        return None
    return {
        "conflict": schemathesis.CallOutcome.CONFLICT,
        "reference_not_found": schemathesis.CallOutcome.UNREACHABLE,
    }.get(response.json()["type"])
"""
    )
    assert cli.run_openapi_app(app, *args, "--max-examples=10", hooks=module) == snapshot_cli


@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
@pytest.mark.snapshot(replace_phase_statistic=True)
def test_classify_call_outcome_error_is_reported(ctx, cli, snapshot_cli, phase):
    api = ctx.openapi.apps.users_crud()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def classify_call_outcome(context, case, response):
    raise AttributeError("test hook error")
"""
    )
    assert cli.run(api.schema_url, "--max-examples=1", f"--phases={phase}", hooks=module) == snapshot_cli
