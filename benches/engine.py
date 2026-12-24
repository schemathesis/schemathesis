"""CPU cost of whole engine phases."""

import json
import pathlib
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import yaml

import schemathesis
from schemathesis.checks import load_all_checks
from schemathesis.config import HealthCheck
from schemathesis.engine import from_schema
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis import setup
from schemathesis.schemas import BaseSchema
from schemathesis.specs.openapi._caches import clear_all
from tools.corpus.io import load_from_corpus
from tools.stub_call import install_stub_call
from tools.users_api import serve_users_api

CURRENT_DIR = pathlib.Path(__file__).parent.absolute()

setup()
# Otherwise GraphQL runs get most checks only after an Open API benchmark loaded them.
load_all_checks()


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((CURRENT_DIR / "schemas" / f"{name}.yaml").read_text())


LARGE_PAYLOAD = _load("large_payload")
STATEFUL_USERS = _load("stateful_users")
# Hundreds of operations with nested request bodies.
SAGEMAKER = load_from_corpus("amazonaws.com/sagemaker/2017-07-24.json", "openapi-3.0")
SAGEMAKER_OPERATIONS = [
    f"POST /#X-Amz-Target=SageMaker.{name}"
    for name in (
        "AddAssociation",
        "CreateProject",
        "ListEndpointConfigs",
        "UpdateDomain",
        "UpdateNotebookInstance",
        "UpdateSpace",
    )
]
UNIVERSE = load_from_corpus("universe.json", "graphql")
UNIVERSE_OPERATIONS = [
    "Query.addOn",
    "Query.host",
    "Query.manageTickets",
    "Query.orderItem",
    "Query.timeSlotSelect",
    "Mutation.addOnCreate",
    "Mutation.createCustomReport",
    "Mutation.discountsCreate",
    "Mutation.hostGaIntegrationUpdate",
    "Mutation.ratesUpdate",
]
# Each user breaks the schema in the same five ways.
INVALID_USERS = json.dumps(
    {
        "users": [
            {"id": None, "username": None, "email": index, "createdAt": index, "updatedAt": None}
            for index in range(200)
        ],
        "total": 200,
    }
).encode()


def load_for_phase(
    raw_schema: dict[str, Any],
    phase: str,
    *,
    continue_on_failure: bool = False,
    max_examples: int | None = None,
    modes: list[GenerationMode] | None = None,
    loader: Callable[[dict[str, Any]], BaseSchema] = schemathesis.openapi.from_dict,
) -> BaseSchema:
    schema = loader(raw_schema)
    schema.config.update(
        base_url="http://127.0.0.1:8080/",
        suppress_health_check=list(HealthCheck),
        continue_on_failure=continue_on_failure,
    )
    # Replayed examples and an unseeded generator both move the number of cases a round produces.
    schema.config.generation.update(database="none", deterministic=True, max_examples=max_examples, modes=modes)
    # Values cached on disk by one round would change the requests of the next.
    schema.config.cache.enabled = False
    schema.config.seed = 1
    schema.config.phases.update(phases=[phase])
    return schema


def run_engine(schema: BaseSchema) -> None:
    for _ in from_schema(schema).execute():
        pass


class InlineThread(threading.Thread):
    def start(self) -> None:
        self.run()

    def join(self, timeout: float | None = None) -> None:
        """The work ends inside `start`."""


@pytest.fixture(autouse=True)
def _inline_workers(monkeypatch):
    # Otherwise the main thread waits for the worker, and CodSpeed reports a benchmark dominated by system calls.
    monkeypatch.setattr(threading, "Thread", InlineThread)


def _run_phase(
    raw_schema: dict[str, Any],
    phase: str,
    max_examples: int | None = None,
    operations: list[str] | None = None,
    modes: list[GenerationMode] | None = None,
    loader: Callable[[dict[str, Any]], BaseSchema] = schemathesis.openapi.from_dict,
) -> None:
    # Drop what a previous iteration memoized, so each one pays for a cold run.
    clear_all()
    # Most runs hit a failure early, which would otherwise end the phase after one case per operation.
    schema = load_for_phase(
        raw_schema, phase, continue_on_failure=True, max_examples=max_examples, modes=modes, loader=loader
    )
    run_engine(schema if operations is None else schema.include(name=operations))


@contextmanager
def _fixed_response(content: bytes) -> Iterator[None]:
    uninstall = install_stub_call(content=content)
    try:
        yield
    finally:
        uninstall()


def _run_phase_against_users_api(phase: str, max_examples: int) -> None:
    # Created users and posts must not outlive an iteration, or the next one gets different responses.
    with serve_users_api():
        _run_phase(STATEFUL_USERS, phase, max_examples)


@pytest.mark.benchmark(group="engine-phase")
def test_fuzzing_phase_users_api(benchmark):
    benchmark(_run_phase_against_users_api, "fuzzing", max_examples=10)


@pytest.mark.benchmark(group="engine-phase")
def test_stateful_phase_users_api(benchmark):
    benchmark(_run_phase_against_users_api, "stateful", max_examples=5)


@pytest.mark.benchmark(group="engine-phase")
def test_negative_fuzzing_phase_many_operations(benchmark):
    with _fixed_response(b"{}"):
        benchmark(
            _run_phase,
            SAGEMAKER,
            "fuzzing",
            max_examples=5,
            operations=SAGEMAKER_OPERATIONS,
            modes=[GenerationMode.NEGATIVE],
        )


@pytest.mark.benchmark(group="engine-phase")
def test_fuzzing_phase_graphql(benchmark):
    with _fixed_response(b'{"data": {}}'):
        benchmark(
            _run_phase,
            UNIVERSE,
            "fuzzing",
            max_examples=5,
            operations=UNIVERSE_OPERATIONS,
            loader=schemathesis.graphql.from_dict,
        )


@pytest.mark.benchmark(group="engine-phase")
def test_fuzzing_phase_invalid_list_response(benchmark):
    with _fixed_response(INVALID_USERS):
        benchmark(_run_phase, STATEFUL_USERS, "fuzzing", max_examples=10, operations=["GET /users"])


@pytest.mark.benchmark(group="engine-phase")
def test_coverage_phase(benchmark):
    # The fixed response fails a check for most cases, so this one covers the cost of recording failures.
    with _fixed_response(b'{"id": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}'):
        benchmark(_run_phase, LARGE_PAYLOAD, "coverage")
