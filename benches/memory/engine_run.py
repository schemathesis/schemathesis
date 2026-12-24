import gc
import json
import pathlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import yaml

import schemathesis
from schemathesis.config import HealthCheck
from schemathesis.engine import from_schema
from tools.stub_call import install_stub_call

CURRENT_DIR = pathlib.Path(__file__).parent.absolute()


install_stub_call()


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((CURRENT_DIR.parent / "schemas" / f"{name}.yaml").read_text())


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


LARGE_PAYLOAD = _load("large_payload")
STATEFUL_USERS = _load("stateful_users")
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
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.update(
        base_url="http://127.0.0.1:8080/",
        suppress_health_check=list(HealthCheck),
        continue_on_failure=continue_on_failure,
    )
    # A fresh draw sequence per round measures exploration, not memory: replayed examples and an
    # unseeded generator both move the number of cases a round produces.
    schema.config.generation.update(database="none", deterministic=True, max_examples=max_examples)
    schema.config.seed = 1
    schema.config.phases.update(phases=[phase])
    with _garbage_collection():
        for _ in from_schema(schema).execute():
            pass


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


def _run_cli(path: str) -> None:
    from click.testing import CliRunner

    from schemathesis.cli import schemathesis as cli

    with _garbage_collection():
        CliRunner().invoke(
            cli,
            [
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
    path = tmp_path_factory.mktemp("schemas") / "wide_properties.json"
    path.write_text(json.dumps(WIDE_PROPERTIES_CLI))
    benchmark(_run_cli, path)
