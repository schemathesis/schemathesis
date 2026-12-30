from __future__ import annotations

import json
import os
import signal
import struct
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

import hypothesis
import pytest
import requests
import urllib3
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis.database import InMemoryExampleDatabase
from hypothesis.errors import NoSuchExample
from hypothesis.strategies import SearchStrategy

from schemathesis import Case
from schemathesis.checks import CheckContext
from schemathesis.cli import EventHandler, handler
from schemathesis.config import ChecksConfig
from schemathesis.core.deserialization import deserialize_yaml
from schemathesis.core.errors import format_exception
from schemathesis.core.transforms import deepclone
from schemathesis.engine import Status, events, from_schema
from schemathesis.engine.events import EngineEvent, EngineFinished, NonFatalError, ScenarioFinished
from schemathesis.engine.recorder import Interaction
from schemathesis.engine.run import PhaseName
from schemathesis.generation.stateful.state_machine import DEFAULT_STATE_MACHINE_SETTINGS, APIStateMachine
from schemathesis.schemas import APIOperation, BaseSchema
from test.apps.builders import with_default_responses

HERE = os.path.dirname(os.path.abspath(__file__))
# More levels than the JSON parser of any supported Python version can read.
DEEPLY_NESTED_ARRAY = "[" * 200_000 + "]" * 200_000


def profile_max_examples() -> int | None:
    # `max_examples` set via `--hypothesis-profile`, or None under the default profile.
    value = settings().max_examples
    return None if value == 100 else value


def run_given(
    *args: Any,
    max_examples: int,
    derandomize: bool = False,
    phases: Sequence[hypothesis.Phase] | None = None,
    seed: int | None = None,
    **kwargs: Any,
) -> Callable[[Callable], None]:
    """Run the decorated function as a Hypothesis test right away; `--hypothesis-profile` overrides `max_examples`."""
    options: dict[str, Any] = {"derandomize": True} if derandomize else {}
    if phases is not None:
        options["phases"] = phases

    def run(test: Callable) -> None:
        wrapped = given(*args, **kwargs)(
            settings(
                max_examples=profile_max_examples() or max_examples,
                deadline=None,
                database=None,
                suppress_health_check=list(HealthCheck),
                **options,
            )(test)
        )
        if seed is not None:
            wrapped = hypothesis.seed(seed)(wrapped)
        wrapped()

    return run


T = TypeVar("T")


# Not an `Exception`, so Hypothesis stops at the first match instead of replaying and reporting it as a failure.
class Found(BaseException):
    pass


def find_first(strategy: SearchStrategy[T], condition: Callable[[T], object], *, max_examples: int) -> T:
    """Return the first drawn value satisfying `condition`; unlike `hypothesis.find`, skip shrinking it."""

    @settings(
        max_examples=max_examples,
        phases=[hypothesis.Phase.generate],
        database=None,
        deadline=None,
        suppress_health_check=list(HealthCheck),
    )
    @given(strategy)
    def search(value: T) -> None:
        if condition(value):
            raise Found(value)

    try:
        search()
    except Found as found:
        return found.args[0]
    raise NoSuchExample(repr(condition))


def iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield name
            yield from iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_strings(item)


def objects_at(value: Any, path: Sequence[str]) -> list[Any]:
    """Values at `path` in `value`, where `*` stands for every array item."""
    if not path:
        return [value]
    head, *rest = path
    if head == "*":
        return [found for item in value for found in objects_at(item, rest)] if isinstance(value, list) else []
    return objects_at(value[head], rest) if isinstance(value, dict) and head in value else []


def get_schema_path(schema_name: str) -> str:
    return os.path.join(HERE, "data", schema_name)


def to_float32(value: float) -> float:
    """Narrow a double to single precision, mirroring how a server stores a `format: float` value."""
    try:
        return struct.unpack("<f", struct.pack("<f", value))[0]
    except OverflowError:
        return float("inf") if value > 0 else float("-inf")


def merge_recursively(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Merge `b` into `a` in place and return `a`."""
    for key in b:
        if key in a:
            if isinstance(a[key], dict) and isinstance(b[key], dict):
                merge_recursively(a[key], b[key])
            else:
                a[key] = b[key]
        else:
            a[key] = b[key]
    return a


def shared_branches(keyword: str, last: dict[str, Any], levels: int = 40) -> dict[str, Any]:
    """Schemas `Left0` and `Right0` composed of both schemas of the next level, down to `last`."""
    schemas = {
        f"{side}{level}": {keyword: [{"$ref": f"#/components/schemas/{name}{level + 1}"} for name in ("Left", "Right")]}
        for level in range(levels)
        for side in ("Left", "Right")
    }
    return {**schemas, f"Left{levels}": last, f"Right{levels}": last}


def make_schema(schema_name: str = "simple_swagger.yaml", **kwargs: Any) -> dict[str, Any]:
    schema = deepclone(load_schema(schema_name))
    if "paths" in kwargs:
        del schema["paths"]
        kwargs["paths"] = with_default_responses(kwargs["paths"])
    return merge_recursively(kwargs, schema)


@lru_cache
def load_schema(schema_name: str) -> dict[str, Any]:
    path = get_schema_path(schema_name)
    with open(path) as fd:
        return deserialize_yaml(fd)


def integer(**kwargs: Any) -> dict[str, Any]:
    return {"type": "integer", "in": "query", **kwargs}


def noop(value: Any) -> bool:
    return True


def _assert_value(value: Any, type: type, predicate: Callable = noop) -> None:
    assert isinstance(value, type)
    assert predicate(value)


def assert_int(value: Any, predicate: Callable = noop) -> None:
    _assert_value(value, int, predicate)


def assert_str(value: Any, predicate: Callable = noop) -> None:
    _assert_value(value, str, predicate)


def assert_list(value: Any, predicate: Callable = noop) -> None:
    _assert_value(value, list, predicate)


def assert_requests_call(case: Case):
    """Assert `requests` accepts every generated parameter of `case`."""
    with pytest.raises((requests.exceptions.ConnectionError, urllib3.exceptions.NewConnectionError)):
        # Windows can be slow to report the connection error, so the call has a timeout.
        case.call(base_url="http://127.0.0.1:1", timeout=0.001)


def load_yaml_or_fail(path: str | os.PathLike, *, context: str = "") -> dict:
    """Load YAML; surface raw file + caller context if it doesn't parse to a dict."""
    raw = Path(path).read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict), (
        f"YAML at {path} parsed to {type(parsed).__name__} (expected dict). "
        f"File size: {len(raw)} bytes.{_format_context(context)}\n--- raw ---\n{raw}\n--- end raw ---"
    )
    return parsed


def ignored_warning_filters(config: pytest.Config) -> list[str]:
    return [line for line in config.getini("filterwarnings") if line.startswith("ignore:")]


def load_ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def load_json_or_fail(path: str | os.PathLike, *, context: str = "") -> Any:
    """Load JSON; surface raw file + caller context on parse failure or None result."""
    raw = Path(path).read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"JSON at {path} failed to parse: {exc}. File size: {len(raw)} bytes."
            f"{_format_context(context)}\n--- raw ---\n{raw}\n--- end raw ---"
        ) from exc
    assert parsed is not None, (
        f"JSON at {path} parsed to None. File size: {len(raw)} bytes."
        f"{_format_context(context)}\n--- raw ---\n{raw}\n--- end raw ---"
    )
    return parsed


def _format_context(context: str) -> str:
    return f"\n--- context ---\n{context}\n--- end context ---" if context else ""


E = TypeVar("E", bound=EngineEvent)


class EventStream:
    def __init__(
        self,
        schema,
        *,
        checks=None,
        phases=None,
        seed=None,
        max_examples=None,
        deterministic=None,
        headers=None,
        auth=None,
        workers=1,
        max_failures=None,
        max_time=None,
        request_timeout=None,
        tls_verify=None,
        with_security_parameters=True,
        parameters=None,
        max_steps=None,
        modes=None,
    ):
        schema.config.checks.update(
            included_check_names=[c.__name__ for c in checks] if checks else ["not_a_server_error"],
        )
        phases = phases or [PhaseName.EXAMPLES, PhaseName.FUZZING, PhaseName.STATEFUL_TESTING]
        schema.config.phases.update(phases=[phase.value.lower() for phase in phases])
        database = schema.config.generation.database
        if database is None and not deterministic:
            database = "none"
        schema.config.generation.update(
            max_examples=max_examples,
            deterministic=deterministic,
            with_security_parameters=with_security_parameters,
            modes=modes,
            database=database,
        )
        schema.config.update(headers=headers, workers=workers, request_timeout=request_timeout, tls_verify=tls_verify)
        if auth is not None:
            schema.config.auth.update(basic=auth)
        if seed is not None:
            schema.config.seed = seed
        schema.config.max_failures = max_failures
        schema.config.max_time = max_time
        if max_steps is not None:
            schema.config.phases.stateful.max_steps = max_steps
        if parameters is not None:
            result = schema.config.parameters or {}
            for name, value in parameters.items():
                result[name] = value
            schema.config.parameters = result
        self.schema = from_schema(schema)

    def execute(self) -> EventStream:
        self.events = list(self.schema.execute())
        return self

    def find(self, ty: type[E], **attrs) -> E | None:
        """First event of type `ty` whose attributes match `attrs`, each a value or a predicate."""
        return next(
            (
                e
                for e in self.events
                if isinstance(e, ty)
                and all(v(getattr(e, k)) if callable(v) else getattr(e, k) == v for k, v in attrs.items())
            ),
            None,
        )

    def find_all(self, ty: type[E], **attrs) -> list[E]:
        """All events of type `ty` whose attributes match `attrs`, each a value or a predicate."""
        return [
            e
            for e in self.events
            if isinstance(e, ty)
            and all(v(getattr(e, k)) if callable(v) else getattr(e, k) == v for k, v in attrs.items())
        ]

    def find_all_interactions(self) -> list[Interaction]:
        return sum([list(event.recorder.interactions.values()) for event in self.find_all(events.ScenarioFinished)], [])

    def assert_errors(self):
        assert self.find(NonFatalError) is not None

    def assert_no_errors(self):
        event = self.find(NonFatalError)
        assert event is None, format_exception(event.value)

    def assert_after_execution_status(self, status: Status) -> None:
        assert self.find_all(ScenarioFinished)[-1].status == status

    @property
    def failures_count(self) -> int:
        result = 0
        for event in self.events:
            if (isinstance(event, events.ScenarioFinished) and event.status == Status.FAILURE) or (
                isinstance(event, events.PhaseFinished)
                and event.phase.name == PhaseName.STATEFUL_TESTING
                and event.phase.is_enabled
                and event.status == Status.FAILURE
            ):
                result += 1
        return result

    def assert_no_failures(self):
        assert self.failures_count == 0
        # A run that checked nothing has no failures either; only a registered check runs.
        assert any(
            nodes for event in self.find_all(events.ScenarioFinished) for nodes in event.recorder.checks.values()
        ), "No check ran"

    @property
    def finished(self) -> EngineFinished | None:
        return self.find(EngineFinished)


def check_context(config=None, *, recorder=None, override=None, headers=None, transport_kwargs=None):
    return CheckContext(
        override=override,
        auth=None,
        headers=headers,
        config=config or ChecksConfig(),
        transport_kwargs=transport_kwargs,
        recorder=recorder,
        response_checks=None,
    )


def make_case(ctx, schema: BaseSchema, definition: dict[str, Any]) -> Case:
    return ctx.openapi.from_full_schema({**schema.raw_schema, "paths": {"/path": {"get": definition}}})["/path"][
        "GET"
    ].Case()


@contextmanager
def refusing_url() -> Iterator[str]:
    # No test server can take a privileged port; a bound socket that never listens times out on macOS instead.
    yield "http://127.0.0.1:1"


def allure_results(allure_dir: str | os.PathLike) -> list[Any]:
    result_files = list(Path(allure_dir).glob("*-result.json"))
    assert result_files
    return [load_json_or_fail(path) for path in result_files]


def crash_cache_dir(tmp_path: Path) -> Path:
    return tmp_path / ".schemathesis" / "default" / "cache" / "crashes"


def internal_error_dir(tmp_path: Path) -> Path:
    return tmp_path / ".schemathesis" / "default" / "cache" / "errors"


def openapi_url(ctx):
    return ctx.openapi.apps.success().schema_url


def graphql_url(ctx):
    return ctx.graphql.apps.books().schema_url


def saved_example_keys(state_machine: type[APIStateMachine]) -> set[bytes]:
    """Example database keys a state machine saves to when its first response fails."""
    database = InMemoryExampleDatabase()

    class Failing(state_machine):
        def validate_response(self, response: Any, case: Case, **kwargs: Any) -> None:
            raise AssertionError

    with pytest.raises(AssertionError):
        Failing.run(settings=settings(DEFAULT_STATE_MACHINE_SETTINGS, database=database, max_examples=1))
    return set(database.data)


def always_suggest(operation: APIOperation, *schemas: dict, parameter: str) -> None:
    """Suggest `schemas` so that every generated case takes one of them, which a few cases are then enough to show."""
    operation.schema.suggestions.add(
        schemas, source="hooks", operation=operation.label, parameter=parameter, probability=1.0
    )


class _InterruptedOnDeletion:
    def __del__(self):
        signal.raise_signal(signal.SIGINT)


def interrupt_during_finalization() -> None:
    instance = _InterruptedOnDeletion()
    del instance


def raise_on_event(
    event_type: type | tuple[type, ...],
    error: BaseException | type[BaseException],
    *,
    condition: Callable[[Any], bool] = lambda event: True,
) -> None:
    # Registers a custom CLI handler.
    @handler()
    class BrokenHandler(EventHandler):
        def handle_event(self, ctx: Any, event: Any) -> None:
            if isinstance(event, event_type) and condition(event):
                raise error


def lone_surrogate_operation(ctx, location: str, schema: dict[str, Any]) -> APIOperation:
    if location == "query":
        definition = {"parameters": [ctx.openapi.parameter("query", "value", schema)]}
    else:
        body = {"type": "object", "properties": {"value": schema}, "required": ["value"]}
        definition = {"requestBody": ctx.openapi.request_body(body)}
    return ctx.openapi.load_operation("POST /foo", definition)


def inferred_links(graph):
    return [
        [entry.producer_operation_ref, entry.status_code, definition.to_openapi()]
        for entry in graph.iter_links()
        for definition in entry.links.values()
    ]


def bounding_box_operation(ctx) -> APIOperation:
    # A positional array query parameter: west, south, east, north.
    schema = ctx.openapi.load_schema(
        {
            "/box": {
                "parameters": [
                    ctx.openapi.parameter(
                        "query",
                        "box",
                        {
                            "type": "array",
                            "minItems": 4,
                            "maxItems": 4,
                            "prefixItems": [
                                {"type": "number", "minimum": -180.0, "maximum": 180.0},
                                {"type": "number", "minimum": -90.0, "maximum": 90.0},
                                {"type": "number", "minimum": -180.0, "maximum": 180.0},
                                {"type": "number", "minimum": -90.0, "maximum": 90.0},
                            ],
                            "items": {"type": "number", "minimum": -180.0, "maximum": 180.0},
                        },
                        required=None,
                    )
                ],
                "get": {},
            },
        },
        version="3.1.0",
    )
    return schema["/box"]["GET"]
