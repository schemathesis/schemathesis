from __future__ import annotations

import os
import platform
import threading
from pathlib import Path

import pytest
from flask import request

from schemathesis.core.cache import Entry, Kind, Manifest, Request, load, write
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.engine.run.probes import HEADER_NAME
from test.utils import load_ndjson


def _seed(directory: Path, entries: list[Entry]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    manifest = Manifest(
        format_version=1,
        schemathesis_version=SCHEMATHESIS_VERSION,
        schema_location="openapi.yaml",
        base_url="http://example.com",
        created_at="2026-05-05T10:00:00Z",
    )
    write(directory, manifest, entries)


def test_no_cache_row_when_cache_empty(ctx, cli, snapshot_cli, tmp_path):
    api = ctx.openapi.apps.success()
    assert (
        cli.run(
            api.schema_url,
            "--max-examples=1",
            "--phases=fuzzing",
            config={"cache": {"directory": str(tmp_path / "cache")}},
        )
        == snapshot_cli
    )


def test_cache_row_shows_replayed_count(ctx, cli, snapshot_cli, tmp_path):
    api = ctx.openapi.apps.unimplemented_method()
    cache_dir = tmp_path / "cache"
    _seed(
        cache_dir,
        [
            Entry(
                id=1,
                kind=Kind.METHOD_NOT_ALLOWED,
                operation="POST /missing",
                request=Request(
                    method="POST",
                    headers={"content-type": "application/json"},
                    body={"name": "x"},
                ),
            )
        ],
    )
    ndjson_path = tmp_path / "events.ndjson"

    assert (
        cli.run(
            api.schema_url,
            "--max-examples=1",
            "--phases=fuzzing",
            config={
                "cache": {"directory": str(cache_dir)},
                "reports": {"ndjson": {"enabled": True, "path": str(ndjson_path)}},
            },
        )
        == snapshot_cli
    )
    events = load_ndjson(ndjson_path)
    (probing,) = [
        event["PhaseFinished"]["payload"]["cache"]
        for event in events
        if event.get("PhaseFinished", {}).get("phase", {}).get("name") == "setup"
    ]
    (summary,) = [event["EngineFinished"]["payload"]["cache"] for event in events if "EngineFinished" in event]
    assert (probing, summary) == (
        {"replayed": 1, "dropped": 0, "skipped": 0, "available": True},
        {"observations_total": 0},
    )


def test_cache_row_shows_unavailable_when_corrupt(ctx, cli, snapshot_cli, tmp_path):
    api = ctx.openapi.apps.success()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "manifest.json").write_text("not json", encoding="utf-8")
    (cache_dir / "entries.jsonl").write_text("", encoding="utf-8")

    assert (
        cli.run(
            api.schema_url,
            "--max-examples=1",
            "--phases=fuzzing",
            config={"cache": {"directory": str(cache_dir)}},
        )
        == snapshot_cli
    )


def test_cache_row_shows_unavailable_when_directory_is_unreadable(ctx, cli, snapshot_cli, tmp_path):
    api = ctx.openapi.apps.success()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(mode=0)
    try:
        if os.access(cache_dir, os.R_OK):
            pytest.skip("filesystem ignored mode 0 (likely running as root or Windows)")
        result = cli.run(
            api.schema_url,
            "--max-examples=1",
            "--phases=fuzzing",
            config={"cache": {"directory": str(cache_dir)}},
        )
    finally:
        cache_dir.chmod(0o755)
    assert result == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod does not make a directory read-only on Windows")
def test_run_succeeds_when_cache_directory_is_read_only(ctx, cli, snapshot_cli, tmp_path):
    api = ctx.openapi.apps.success()
    cache_dir = tmp_path / "cache"
    _seed(
        cache_dir,
        [
            Entry(
                id=1,
                kind=Kind.METHOD_NOT_ALLOWED,
                operation="POST /vanished",
                request=Request(method="POST"),
            ),
            # The path is still in the schema, but not with this method.
            Entry(
                id=2,
                kind=Kind.METHOD_NOT_ALLOWED,
                operation="POST /api/success",
                request=Request(method="POST"),
            ),
        ],
    )
    # Crash records go to a subdirectory; keep it writable so only the cache write fails.
    (cache_dir / "crashes").mkdir()
    cache_dir.chmod(0o555)
    try:
        result = cli.run(
            api.schema_url,
            "--max-examples=1",
            "--phases=fuzzing",
            config={"cache": {"directory": str(cache_dir)}},
        )
    finally:
        cache_dir.chmod(0o755)
    assert result == snapshot_cli
    assert [entry.operation for entry in load(cache_dir)[1]] == ["POST /vanished", "POST /api/success"]


@pytest.mark.parametrize(
    ("is_hanging", "replayed", "next_run_id"),
    [
        (lambda: request.path == "/first", ["/first"], 2),
        (lambda: HEADER_NAME in request.headers, [], 1),
    ],
    ids=["replay-cut", "no-time-left"],
)
def test_max_time_stops_cache_replay(ctx, cli, snapshot_cli, tmp_path, is_hanging, replayed, next_run_id, run_clock):
    paths = ["/first", "/second", "/third"]
    app = ctx.openapi.make_flask_app({path: {"get": {}} for path in paths})
    release = threading.Event()
    received = []

    @app.before_request
    def hang():
        if request.path in paths:
            received.append(request.path)
        if is_hanging():
            release.wait(timeout=5)
            run_clock.advance_to(2)
        if request.path not in paths:
            return None
        return "", 405

    url = ctx.openapi.serve(app).schema_url
    cache_dir = tmp_path / "cache"
    entries = [
        Entry(id=id_, kind=Kind.METHOD_NOT_ALLOWED, operation=f"GET {path}", request=Request(method="GET"))
        for id_, path in enumerate(paths, start=1)
    ]
    _seed(cache_dir, entries)
    try:
        result = cli.run(
            url,
            "--phases=fuzzing",
            "--max-time=2",
            "--request-timeout=30",
            "--checks=not_a_server_error",
            config={"cache": {"directory": str(cache_dir)}},
        )
    finally:
        release.set()
    assert received == replayed
    manifest, kept = load(cache_dir)
    assert (manifest.next_run_id, kept) == (next_run_id, entries)
    assert result == snapshot_cli
