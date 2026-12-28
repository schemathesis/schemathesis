import json
import platform
from datetime import date

import pytest
from _pytest.main import ExitCode

from schemathesis.baseline import BaselineEntry

BASELINE = "schemathesis-baseline.json"
WITH_BASELINE = {"baseline": BASELINE}
# Catalog apps are titled "Test".
WITH_PROJECT_BASELINE = {"project": [{"title": "Test", "baseline": BASELINE}]}
SERVER_ERROR = {
    "operation": "GET /api/failure",
    "check": "not_a_server_error",
    "failure": "ServerError",
    "signature": "500",
}


INTERRUPT_ON_SECOND_RESPONSE = """
calls = 0

@schemathesis.hook
def after_call(context, case, response):
    global calls
    calls += 1
    if calls > 1:
        raise KeyboardInterrupt
"""


def write_baseline(tmp_path, *entries):
    (tmp_path / BASELINE).write_text(json.dumps({"format_version": 1, "entries": list(entries)}), encoding="utf-8")


def read_entries(tmp_path):
    return json.loads((tmp_path / BASELINE).read_text())["entries"]


def recorded_operations(tmp_path):
    return [entry["operation"] for entry in read_entries(tmp_path)]


def run(cli, api, *flags, **kwargs):
    return cli.run(api.schema_url, "--checks=not_a_server_error", "--max-examples=1", *flags, **kwargs)


def test_recorded_failure_does_not_fail_the_run(ctx, cli, tmp_path):
    write_baseline(tmp_path, SERVER_ERROR)

    result = run(cli, ctx.openapi.apps.failure(), config=WITH_BASELINE)

    assert result.exit_code == ExitCode.OK, result.stdout


def test_failure_outside_the_baseline_still_fails(ctx, cli, tmp_path):
    write_baseline(tmp_path, {**SERVER_ERROR, "signature": "503"})

    result = run(cli, ctx.openapi.apps.failure(), config=WITH_BASELINE)

    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout


def test_expired_entry_stops_suppressing(ctx, cli, tmp_path):
    write_baseline(tmp_path, {**SERVER_ERROR, "expires": "2020-01-01"})

    result = run(cli, ctx.openapi.apps.failure(), config=WITH_BASELINE)

    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout


def test_entry_naming_another_check_does_not_suppress(ctx, cli, tmp_path):
    write_baseline(tmp_path, {**SERVER_ERROR, "check": "status_code_conformance"})

    result = run(cli, ctx.openapi.apps.failure(), config=WITH_BASELINE)

    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout


def test_no_baseline_configured_is_unchanged(ctx, cli):
    result = run(cli, ctx.openapi.apps.failure())

    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout


def test_recorded_failure_does_not_fail_the_run_with_continue_on_failure(ctx, cli, tmp_path):
    write_baseline(tmp_path, SERVER_ERROR)

    result = run(cli, ctx.openapi.apps.failure(), "--continue-on-failure", config=WITH_BASELINE)

    assert result.exit_code == ExitCode.OK, result.stdout


def test_new_failure_fails_alongside_a_known_one(ctx, cli, tmp_path):
    write_baseline(tmp_path, {**SERVER_ERROR, "operation": "GET /api/multiple_failures"})

    result = run(
        cli,
        ctx.openapi.apps.multiple_failures(),
        "--max-examples=10",
        "--continue-on-failure",
        config=WITH_BASELINE,
    )

    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout


def test_known_failure_does_not_fail_a_flaky_stateful_suite(ctx, cli, tmp_path):
    write_baseline(
        tmp_path,
        {
            "operation": "POST /blocks",
            "check": "positive_data_acceptance",
            "failure": "RejectedPositiveData",
            "signature": "422",
        },
    )

    result = cli.run(
        ctx.openapi.apps.flaky_branch_blocks().schema_url,
        "--phases=stateful",
        "--checks=positive_data_acceptance",
        "--max-examples=25",
        "--seed=6",
        config=WITH_BASELINE,
    )

    assert result.exit_code == ExitCode.OK, result.stdout
    assert "Known failures: 1\n" in result.stdout


@pytest.mark.parametrize("config", [WITH_BASELINE, WITH_PROJECT_BASELINE], ids=["top-level", "project"])
def test_known_failure_output(ctx, cli, tmp_path, snapshot_cli, config):
    write_baseline(tmp_path, SERVER_ERROR, {**SERVER_ERROR, "operation": "GET /api/never-tested"})

    assert run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", config=config) == snapshot_cli


def test_json_report_includes_baseline(ctx, cli, tmp_path):
    unobserved = {**SERVER_ERROR, "operation": "GET /api/never-tested"}
    write_baseline(tmp_path, SERVER_ERROR, unobserved)

    run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--report=json", config=WITH_BASELINE)

    report = json.loads(next((tmp_path / "schemathesis-report").glob("json-*.json")).read_text())
    assert report["baseline"] == {
        "known": 1,
        "new": 0,
        "recorded": None,
        "pruned_ids": None,
        "unobserved": 1,
        "known_ids": [BaselineEntry(**SERVER_ERROR).id],
        "unobserved_ids": [BaselineEntry(**unobserved).id],
        "expired_ids": [],
    }


def test_update_captures_the_failures_it_saw(ctx, cli, tmp_path):
    result = run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--baseline-update", config=WITH_BASELINE)

    # Updating captures what the run found; it does not pass judgement on it.
    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout
    assert [(entry["operation"], entry["failure"], entry["signature"]) for entry in read_entries(tmp_path)] == [
        ("GET /api/failure", "ServerError", "500")
    ]


def test_recorded_failures_are_green_on_the_next_run(ctx, cli, tmp_path):
    api = ctx.openapi.apps.failure()
    run(cli, api, "--phases=fuzzing", "--baseline-update", config=WITH_BASELINE)

    assert run(cli, api, "--phases=fuzzing", config=WITH_BASELINE).exit_code == ExitCode.OK


@pytest.mark.parametrize(
    "config",
    [WITH_BASELINE, WITH_PROJECT_BASELINE, {"baseline": "default.json", **WITH_PROJECT_BASELINE}],
    ids=["top-level", "project", "project-over-top-level"],
)
def test_update_keeps_user_annotations(ctx, cli, tmp_path, config):
    write_baseline(tmp_path, {**SERVER_ERROR, "reason": "tracked in API-1", "ticket": "API-1"})

    result = run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--baseline-update", config=config)

    assert result.exit_code == ExitCode.OK, result.output
    entry = read_entries(tmp_path)[0]
    assert (entry["reason"], entry["ticket"]) == ("tracked in API-1", "API-1")
    assert not (tmp_path / "default.json").exists()


def test_update_stamps_dates(ctx, cli, tmp_path):
    run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--baseline-update", config=WITH_BASELINE)

    today = date.today().isoformat()
    entry = read_entries(tmp_path)[0]
    assert (entry["first_seen"], entry["last_seen"]) == (today, today)


def test_update_keeps_first_seen_and_refreshes_last_seen(ctx, cli, tmp_path):
    write_baseline(tmp_path, {**SERVER_ERROR, "first_seen": "2020-01-01", "last_seen": "2020-01-02"})

    run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--baseline-update", config=WITH_BASELINE)

    entry = read_entries(tmp_path)[0]
    assert (entry["first_seen"], entry["last_seen"]) == ("2020-01-01", date.today().isoformat())


@pytest.mark.parametrize(
    "config", [None, {"project": [{"title": "Another API", "baseline": BASELINE}]}], ids=["none", "other-project"]
)
def test_update_without_a_configured_baseline_is_an_error(ctx, cli, snapshot_cli, config):
    assert run(cli, ctx.openapi.apps.failure(), "--baseline-update", config=config) == snapshot_cli


def test_update_skips_response_time_failures(ctx, cli, tmp_path):
    # Response time flaps with machine load, so an entry for it would never settle.
    cli.run(
        ctx.openapi.apps.slow().schema_url,
        "--max-response-time=0.001",
        "--max-examples=1",
        "--phases=fuzzing",
        "--baseline-update",
        config=WITH_BASELINE,
    )

    assert read_entries(tmp_path) == []


@pytest.mark.parametrize("config", [WITH_BASELINE, WITH_PROJECT_BASELINE], ids=["top-level", "project"])
def test_prune_removes_entries_the_run_disproved(ctx, cli, tmp_path, config):
    write_baseline(tmp_path, {**SERVER_ERROR, "operation": "GET /api/success"})

    run(cli, ctx.openapi.apps.success(), "--phases=fuzzing", "--baseline-prune", config=config)

    assert read_entries(tmp_path) == []


def test_prune_keeps_entries_for_operations_the_run_never_tested(ctx, cli, tmp_path):
    write_baseline(tmp_path, {**SERVER_ERROR, "operation": "GET /api/elsewhere"})

    run(cli, ctx.openapi.apps.success(), "--phases=fuzzing", "--baseline-prune", config=WITH_BASELINE)

    assert recorded_operations(tmp_path) == ["GET /api/elsewhere"]


def test_missing_baseline_is_created_from_the_run(ctx, cli, tmp_path):
    run(cli, ctx.openapi.apps.failure(), f"--baseline={BASELINE}", "--phases=fuzzing")

    assert recorded_operations(tmp_path) == ["GET /api/failure"]


@pytest.mark.parametrize(
    ("flags", "config"),
    [
        (("--baseline=missing-dir/baseline.json",), None),
        ((), {"baseline": "missing-dir/baseline.json"}),
    ],
    ids=["flag", "config"],
)
def test_missing_baseline_directory_is_created(ctx, cli, tmp_path, flags, config):
    run(cli, ctx.openapi.apps.failure(), *flags, "--phases=fuzzing", config=config)

    assert [
        entry["operation"] for entry in json.loads((tmp_path / "missing-dir" / "baseline.json").read_text())["entries"]
    ] == ["GET /api/failure"]


@pytest.mark.parametrize(
    "content",
    [
        b'{"',
        b"\xff",
        b"[]",
        b'{"format_version": 99, "entries": []}',
        b'{"format_version": 1, "entries": {}}',
        b'{"format_version": 1, "entries": ["GET /api/failure"]}',
        b'{"format_version": 1, "entries": [{"operation": "GET /api/failure"}]}',
        json.dumps({"format_version": 1, "entries": [{**SERVER_ERROR, "expires": "soon"}]}).encode(),
    ],
    ids=[
        "invalid-json",
        "invalid-utf8",
        "not-an-object",
        "unsupported-version",
        "entries-not-a-list",
        "entry-not-an-object",
        "entry-missing-fields",
        "invalid-expires",
    ],
)
def test_unusable_baseline_is_a_usage_error(ctx, cli, tmp_path, snapshot_cli, content):
    (tmp_path / BASELINE).write_bytes(content)

    assert run(cli, ctx.openapi.apps.failure(), config=WITH_BASELINE) == snapshot_cli


def test_baseline_pointing_at_a_directory_is_a_usage_error(ctx, cli, tmp_path, snapshot_cli):
    (tmp_path / BASELINE).mkdir()

    assert run(cli, ctx.openapi.apps.failure(), config=WITH_BASELINE) == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
@pytest.mark.parametrize("locked", [f"private/{BASELINE}", "private"], ids=["unreadable", "inaccessible"])
def test_unreadable_baseline_is_a_usage_error(ctx, cli, tmp_path, snapshot_cli, locked):
    private = tmp_path / "private"
    private.mkdir()
    write_baseline(private, SERVER_ERROR)
    (tmp_path / locked).chmod(0)
    try:
        assert run(cli, ctx.openapi.apps.failure(), config={"baseline": f"private/{BASELINE}"}) == snapshot_cli
    finally:
        (tmp_path / locked).chmod(0o755)


def test_baseline_under_a_file_is_reported(ctx, cli, tmp_path, snapshot_cli):
    (tmp_path / "file").touch()

    assert run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--baseline=file/baseline.json") == snapshot_cli


# Every test passes, yet the run exits non-zero because the baseline could not be written.
def test_unsaved_baseline_is_named_in_the_final_line(ctx, cli, tmp_path, snapshot_cli):
    (tmp_path / "file").touch()

    assert run(cli, ctx.openapi.apps.success(), "--phases=fuzzing", "--baseline=file/baseline.json") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
def test_baseline_in_read_only_directory_is_reported(ctx, cli, tmp_path, snapshot_cli):
    (tmp_path / "read-only").mkdir(mode=0o555)

    assert (
        run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--baseline=read-only/baseline.json") == snapshot_cli
    )


@pytest.mark.parametrize("config", [WITH_BASELINE, WITH_PROJECT_BASELINE], ids=["top-level", "project"])
def test_unusable_baseline_is_a_usage_error_in_fuzz(ctx, cli, tmp_path, snapshot_cli, config):
    (tmp_path / BASELINE).write_text('{"', encoding="utf-8")

    assert cli.main("fuzz", ctx.openapi.apps.failure().schema_url, "--max-time=1", config=config) == snapshot_cli


@pytest.mark.parametrize("config", [WITH_BASELINE, WITH_PROJECT_BASELINE], ids=["top-level", "project"])
def test_known_failure_is_summarized_in_fuzz(ctx, cli, tmp_path, config):
    write_baseline(tmp_path, SERVER_ERROR)

    result = cli.main(
        "fuzz",
        ctx.openapi.apps.failure().schema_url,
        "--checks=not_a_server_error",
        "--max-time=30",
        config=config,
    )

    assert "Baseline:\n  Known failures: 1\n" in result.stdout, result.stdout


def test_existing_baseline_is_left_alone_without_a_flag(ctx, cli, tmp_path):
    # Absorbing a regression into a committed baseline has to be something you ask for.
    write_baseline(tmp_path, {**SERVER_ERROR, "operation": "GET /api/elsewhere"})
    before = (tmp_path / BASELINE).read_text()

    run(cli, ctx.openapi.apps.failure(), f"--baseline={BASELINE}", "--phases=fuzzing")

    assert (tmp_path / BASELINE).read_text() == before


def test_interrupted_update_run_does_not_create_the_baseline(ctx, cli, tmp_path):
    module = ctx.write_pymodule(INTERRUPT_ON_SECOND_RESPONSE)

    result = cli.run(
        ctx.openapi.apps.success_and_failure().schema_url,
        "--checks=not_a_server_error",
        "--phases=fuzzing",
        "--baseline-update",
        config={"baseline": str(tmp_path / BASELINE)},
        hooks=module,
    )

    assert result.exit_code == 130, result.stdout
    assert not (tmp_path / BASELINE).exists()


def test_interrupted_prune_run_leaves_the_baseline_unchanged(ctx, cli, tmp_path):
    write_baseline(tmp_path, {**SERVER_ERROR, "signature": "503"})
    before = (tmp_path / BASELINE).read_text()
    module = ctx.write_pymodule(INTERRUPT_ON_SECOND_RESPONSE)

    result = cli.run(
        ctx.openapi.apps.success_and_failure().schema_url,
        "--checks=not_a_server_error",
        "--phases=fuzzing",
        "--baseline-prune",
        config={"baseline": str(tmp_path / BASELINE)},
        hooks=module,
    )

    assert result.exit_code == 130, result.stdout
    assert (tmp_path / BASELINE).read_text() == before


def test_expired_entry_output(ctx, cli, tmp_path, snapshot_cli):
    write_baseline(tmp_path, {**SERVER_ERROR, "expires": "2020-01-01"})

    assert run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", config=WITH_BASELINE) == snapshot_cli


def test_update_run_output(ctx, cli, tmp_path, snapshot_cli):
    assert (
        run(cli, ctx.openapi.apps.failure(), "--phases=fuzzing", "--baseline-update", config=WITH_BASELINE)
        == snapshot_cli
    )


def test_prune_run_output(ctx, cli, tmp_path, snapshot_cli):
    write_baseline(tmp_path, {**SERVER_ERROR, "operation": "GET /api/success"})

    assert (
        run(cli, ctx.openapi.apps.success(), "--phases=fuzzing", "--baseline-prune", config=WITH_BASELINE)
        == snapshot_cli
    )
