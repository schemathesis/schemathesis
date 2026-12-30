import threading

import pytest
from flask import request

from test.apps.catalog.openapi import nested

PARENTS = {"from-operation": "GET /api/parents", "pointer": "/data/*/id"}
CHILDREN = {
    "from-operation": "GET /api/parents/{parentId}/children",
    "pointer": "/data/*/id",
    "parameters": {"path.parentId": {"dictionary": "parents"}},
}


@pytest.mark.parametrize(
    "dictionaries",
    [
        {"parents": PARENTS},
        {"parents": {**PARENTS, "pointer": "/items/*/id"}},
        {"parents": PARENTS, "children": CHILDREN},
        {"parents": {"values": [1, 9]}, "children": CHILDREN},
    ],
    ids=["loaded", "no-values", "nested", "partial"],
)
def test_dictionary_loading_output(ctx, cli, snapshot_cli, dictionaries):
    api = ctx.openapi.serve(nested.parents_with_children())
    assert cli.run(api.schema_url, "--phases=examples", config={"dictionaries": dictionaries}) == snapshot_cli


@pytest.mark.snapshot(replace_traceback=True)
@pytest.mark.parametrize(
    "hook",
    [
        'raise RuntimeError("Bad hook")',
        'kwargs["timeout"] = "soon"',
    ],
    ids=["hook-error", "invalid-request"],
)
def test_dictionary_loading_error_in_before_call_hook(ctx, cli, snapshot_cli, hook):
    api = ctx.openapi.serve(nested.parents_with_children())
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook
def before_call(context, case, kwargs):
    if case.operation.label == "GET /api/parents":
        {hook}
"""
    )
    assert (
        cli.run(api.schema_url, "--phases=examples", config={"dictionaries": {"parents": PARENTS}}, hooks=module)
        == snapshot_cli
    )


def test_dictionary_source_operation_with_unresolvable_reference(ctx, cli, snapshot_cli):
    app = nested.parents_with_children()
    api = ctx.openapi.serve(app)
    path_item = {"get": {"responses": {"200": {"$ref": "#/components/responses/Missing"}}}}
    schema = ctx.makefile({**app.spec, "paths": {**app.spec["paths"], "/api/parents": path_item}})
    assert (
        cli.run(
            str(schema),
            f"--url={api.base_url}",
            "--phases=examples",
            "--include-path=/api/parents/{parentId}/children",
            config={"dictionaries": {"parents": PARENTS}},
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("command", [("run", "--phases=fuzzing"), ("fuzz", "--workers=1")], ids=["run", "fuzz"])
@pytest.mark.parametrize(
    ("hanging", "sent"),
    [
        ("/api/parents", ["/api/parents"]),
        ("/api/parents/1/children", ["/api/parents", "/api/parents/1/children"]),
    ],
    ids=["first-source", "one-of-many-requests"],
)
def test_max_time_cuts_hanging_dictionary_source(ctx, cli, snapshot_cli, command, hanging, sent, run_clock):
    app = nested.parents_with_children()
    release = threading.Event()
    received = []

    @app.server.before_request
    def hang():
        if request.path.startswith("/api/parents"):
            received.append(request.path)
        if request.path == hanging:
            release.wait(timeout=5)
            run_clock.advance_to(2)
            return "", 500
        return None

    api = ctx.openapi.serve(app)
    subcommand, *args = command
    # An operation outside the filter fills the dictionaries, so testing itself sends nothing to it.
    schema = ctx.makefile(
        {**app.spec, "paths": {**app.spec["paths"], "/": {"get": {"responses": {"default": {"description": "OK"}}}}}}
    )
    try:
        result = cli.main(
            subcommand,
            str(schema),
            f"--url={api.base_url}",
            *args,
            "--include-path=/",
            "--max-time=2",
            "--request-timeout=30",
            "--checks=not_a_server_error",
            config={"dictionaries": {"parents": PARENTS, "children": CHILDREN}},
        )
    finally:
        release.set()
    assert received == sent
    assert result == snapshot_cli
