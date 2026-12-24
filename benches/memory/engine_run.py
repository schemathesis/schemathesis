import gc
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from benches.engine import LARGE_PAYLOAD, STATEFUL_USERS, load_for_phase, run_engine
from tools.stub_call import install_stub_call

install_stub_call()


def _wide_properties(block_count: int, field_count: int) -> dict[str, Any]:
    properties = {}
    for block in range(block_count):
        fields = {
            f"field_{block}_{index}": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": index % 5, "maxLength": 40 + index},
                    "count": {"type": "integer", "minimum": index, "maximum": 1000 + index},
                    "tags": {"type": "array", "items": {"type": "string", "pattern": f"^tag{index}[a-z]+$"}},
                    "nested": {
                        "type": "object",
                        "properties": {f"leaf_{leaf}": {"type": "string", "format": "uuid"} for leaf in range(6)},
                        "required": [f"leaf_{leaf}" for leaf in range(3)],
                    },
                },
                "required": ["name", "count"],
            }
            for index in range(field_count)
        }
        properties[f"block_{block}"] = {"type": "object", "properties": fields, "required": list(fields)[:4]}
    return {
        "openapi": "3.0.3",
        "info": {"title": "Wide Properties API", "version": "1.0.0"},
        "paths": {
            "/api/v1/records": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object", "properties": properties}}},
                    },
                    "responses": {"201": {"description": "Created"}, "422": {"description": "Validation error"}},
                }
            }
        },
    }


# CodSpeed recommends under 2M allocations per benchmark, which limits the schemas and example counts here.
WIDE_PROPERTIES = _wide_properties(6, 6)
# The CLI run sends every case, the engine run stops at the first failure.
WIDE_PROPERTIES_CLI = _wide_properties(2, 2)


@contextmanager
def _garbage_collection() -> Iterator[None]:
    # Benchmarks run with the collector off, so peaks would include garbage that a real run frees.
    gc.enable()
    try:
        yield
    finally:
        gc.disable()


def _execute(
    raw_schema: dict[str, Any], phase: str, *, continue_on_failure: bool = False, max_examples: int | None = None
) -> None:
    schema = load_for_phase(raw_schema, phase, continue_on_failure=continue_on_failure, max_examples=max_examples)
    with _garbage_collection():
        run_engine(schema)


@pytest.mark.benchmark(group="engine-run")
def test_large_payload_fuzzing(benchmark):
    # Every stub response fails a check, which would otherwise end the phase after one case per operation
    benchmark(_execute, LARGE_PAYLOAD, "fuzzing", continue_on_failure=True, max_examples=15)


@pytest.mark.benchmark(group="engine-run")
def test_large_payload_coverage(benchmark):
    benchmark(_execute, LARGE_PAYLOAD, "coverage", continue_on_failure=True)


@pytest.mark.benchmark(group="engine-run")
def test_wide_properties_coverage(benchmark):
    benchmark(_execute, WIDE_PROPERTIES, "coverage")


@pytest.mark.benchmark(group="engine-run")
def test_stateful_users(benchmark):
    benchmark(_execute, STATEFUL_USERS, "stateful", max_examples=20)


def _run_cli(path: str, config_path: str) -> None:
    from click.testing import CliRunner

    from schemathesis.cli import schemathesis as cli

    with _garbage_collection():
        CliRunner().invoke(
            cli,
            [
                f"--config-file={config_path}",
                "run",
                str(path),
                "--phases=coverage",
                "--continue-on-failure",
                "-u",
                "http://127.0.0.1:8080/",
                "--seed=1",
            ],
            catch_exceptions=False,
        )


@pytest.mark.benchmark(group="cli-run")
def test_wide_properties_cli(benchmark, tmp_path_factory):
    directory = tmp_path_factory.mktemp("schemas")
    path = directory / "wide_properties.json"
    path.write_text(json.dumps(WIDE_PROPERTIES_CLI))
    # Values cached on disk by one round would change the requests of the next.
    config_path = directory / "schemathesis.toml"
    config_path.write_text("[cache]\nenabled = false\n")
    benchmark(_run_cli, path, config_path)
