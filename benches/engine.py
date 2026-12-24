"""CPU cost of whole engine phases."""

import pathlib
import threading
from typing import Any

import pytest
import yaml

import schemathesis
from schemathesis.config import HealthCheck
from schemathesis.engine import from_schema
from schemathesis.generation.hypothesis import setup
from schemathesis.schemas import BaseSchema
from schemathesis.specs.openapi._caches import clear_all
from tools.stub_call import install_stub_call

CURRENT_DIR = pathlib.Path(__file__).parent.absolute()

setup()


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((CURRENT_DIR / "schemas" / f"{name}.yaml").read_text())


LARGE_PAYLOAD = _load("large_payload")
STATEFUL_USERS = _load("stateful_users")


def load_for_phase(
    raw_schema: dict[str, Any], phase: str, *, continue_on_failure: bool = False, max_examples: int | None = None
) -> BaseSchema:
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.update(
        base_url="http://127.0.0.1:8080/",
        suppress_health_check=list(HealthCheck),
        continue_on_failure=continue_on_failure,
    )
    # Replayed examples and an unseeded generator both move the number of cases a round produces.
    schema.config.generation.update(database="none", deterministic=True, max_examples=max_examples)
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


@pytest.fixture(autouse=True)
def _stub_call():
    # Stateful links read `id` from responses.
    uninstall = install_stub_call(content=b'{"id": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}')
    yield
    uninstall()


def _run_phase(raw_schema: dict[str, Any], phase: str, max_examples: int | None = None) -> None:
    # Drop what a previous iteration memoized, so each one pays for a cold run.
    clear_all()
    # Most stub responses fail a check, which would otherwise end the phase after one case per operation.
    run_engine(load_for_phase(raw_schema, phase, continue_on_failure=True, max_examples=max_examples))


@pytest.mark.benchmark(group="engine-phase")
def test_fuzzing_phase(benchmark):
    benchmark(_run_phase, LARGE_PAYLOAD, "fuzzing", max_examples=10)


@pytest.mark.benchmark(group="engine-phase")
def test_coverage_phase(benchmark):
    benchmark(_run_phase, LARGE_PAYLOAD, "coverage")


@pytest.mark.benchmark(group="engine-phase")
def test_stateful_phase(benchmark):
    benchmark(_run_phase, STATEFUL_USERS, "stateful", max_examples=5)
