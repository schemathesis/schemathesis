import json
import pathlib
from io import StringIO

import pytest

import schemathesis
from schemathesis.config import SchemathesisConfig
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import deepclone, encode_pointer
from schemathesis.engine import events, from_schema
from schemathesis.generation.hypothesis import setup
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.modes import GenerationMode
from schemathesis.reporting.har import HarWriter
from schemathesis.reporting.vcr import VcrWriter
from schemathesis.specs.openapi._caches import clear_all
from schemathesis.specs.openapi._hypothesis import get_parameters_strategy
from schemathesis.specs.openapi.stateful import dependencies
from tools.corpus.io import load_from_corpus, read_corpus_file
from tools.stub_call import install_stub_call

CURRENT_DIR = pathlib.Path(__file__).parent.absolute()
CATALOG_DIR = CURRENT_DIR / "data"

setup()
CONFIG = SchemathesisConfig()

CORPUS_OPENAPI_30 = read_corpus_file("openapi-3.0")
CORPUS_SWAGGER_20 = read_corpus_file("swagger-2.0")
# Small size (~2k lines in YAML)
BBCI = load_from_corpus("bbci.co.uk/1.0.json", CORPUS_OPENAPI_30)
BBCI_SCHEMA = schemathesis.openapi.from_dict(BBCI)
# Medium size (~8k lines in YAML)
VMWARE = load_from_corpus("vmware.local/vrni/1.0.0.json", CORPUS_OPENAPI_30)
VMWARE_SCHEMA = schemathesis.openapi.from_dict(VMWARE)
# Large size (~92k lines in YAML)
STRIPE = load_from_corpus("stripe.com/2022-11-15.json", CORPUS_OPENAPI_30)
STRIPE_SCHEMA = schemathesis.openapi.from_dict(STRIPE)
# Medium GraphQL schema (~6k lines)
UNIVERSE = load_from_corpus("universe.json", "graphql")
APPVEYOR = load_from_corpus("appveyor.com/1.0.0.json", CORPUS_SWAGGER_20)
OSISOFT = load_from_corpus("osisoft.com/1.11.1.5383.json", CORPUS_SWAGGER_20)

VMWARE_SCHEMA.config.generation.update(max_examples=1, database="none", no_shrink=True)
VMWARE_SCHEMA.config.seed = 42
VMWARE_SCHEMA.config.phases.update(phases=["examples", "fuzzing"])


install_stub_call(headers={}, content=b"")


def _load_new(loader, raw_schema):
    # Operations, lookups and strategies are cached, so every round needs a new schema.
    clear_all()
    return (loader(raw_schema, config=CONFIG),), {}


@pytest.mark.benchmark(group="iter-operations")
@pytest.mark.parametrize(
    "raw_schema, loader",
    [
        (VMWARE, schemathesis.openapi.from_dict),
        (UNIVERSE, schemathesis.graphql.from_dict),
        (OSISOFT, schemathesis.openapi.from_dict),
    ],
    ids=("vmware", "universe", "osisoft"),
)
def test_iter_operations(benchmark, raw_schema, loader):
    def _iter_operations(schema):
        for _ in schema.get_all_operations():
            pass

    benchmark.pedantic(_iter_operations, setup=lambda: _load_new(loader, raw_schema))


@pytest.mark.benchmark(group="measure-statistic")
@pytest.mark.parametrize(
    "raw_schema, loader",
    [
        (STRIPE, schemathesis.openapi.from_dict),
        (UNIVERSE, schemathesis.graphql.from_dict),
        (APPVEYOR, schemathesis.openapi.from_dict),
        (OSISOFT, schemathesis.openapi.from_dict),
    ],
    ids=("stripe", "universe", "appveyor", "osisoft"),
)
def test_measure_statistic(benchmark, raw_schema, loader):
    benchmark.pedantic(lambda schema: schema._measure_statistic(), setup=lambda: _load_new(loader, raw_schema))


def _load_vmware():
    (schema,), _ = _load_new(schemathesis.openapi.from_dict, VMWARE)
    return (schema, [operation.ok() for operation in schema.get_all_operations()]), {}


def _look_up_operations(schema, operations):
    for operation in operations:
        _ = schema[operation.path][operation.method]
        schema.find_operation_by_id(operation.definition.raw["operationId"])
        schema.find_operation_by_reference(f"#/paths/{encode_pointer(operation.path)}/{operation.method}")


@pytest.mark.benchmark(group="operation-lookup")
def test_operation_lookup(benchmark):
    benchmark.pedantic(_look_up_operations, setup=_load_vmware)


def _look_up_graphql_operations(schema):
    for root_type in schema:
        for name in schema[root_type]:
            _ = schema[root_type][name]


@pytest.mark.benchmark(group="operation-lookup")
def test_graphql_operation_lookup(benchmark):
    benchmark.pedantic(_look_up_graphql_operations, setup=lambda: _load_new(schemathesis.graphql.from_dict, UNIVERSE))


def _build_parameter_strategies(schema, operations):
    for operation in operations:
        for location in [
            ParameterLocation.HEADER,
            ParameterLocation.COOKIE,
            ParameterLocation.PATH,
            ParameterLocation.QUERY,
        ]:
            get_parameters_strategy(operation, GenerationMode.POSITIVE, location, schema.config.generation)


@pytest.mark.benchmark(group="parameter-strategies")
def test_parameter_strategies(benchmark):
    benchmark.pedantic(_build_parameter_strategies, setup=_load_vmware)


def _write_vcr(recorders, config, seed):
    writer = VcrWriter(StringIO(), config.output)
    writer.open(seed=seed, command="<benchmark>")
    for recorder in recorders:
        writer.write(recorder)
    writer.close()


def _write_har(recorders, config, seed):
    writer = HarWriter(StringIO(), config.output)
    writer.open(seed=seed)
    for recorder in recorders:
        writer.write(recorder)
    writer.close()


@pytest.fixture(scope="module")
def recorders():
    engine = from_schema(VMWARE_SCHEMA)
    recorders = [event.recorder for event in engine.execute() if isinstance(event, events.ScenarioFinished)]
    # An empty list would benchmark writing nothing.
    assert recorders
    return recorders


@pytest.mark.parametrize("schema", [VMWARE_SCHEMA], ids=("vmware",))
@pytest.mark.benchmark(group="vcr")
def test_vcr(benchmark, recorders, schema):
    benchmark(_write_vcr, recorders, schema.config, schema.config.seed)


@pytest.mark.parametrize("schema", [VMWARE_SCHEMA], ids=("vmware",))
@pytest.mark.benchmark(group="har")
def test_har(benchmark, recorders, schema):
    benchmark(_write_har, recorders, schema.config, schema.config.seed)


@pytest.mark.benchmark(group="deepclone")
@pytest.mark.parametrize("schema", [STRIPE], ids=("stripe",))
def test_deepclone(benchmark, schema):
    benchmark(deepclone, schema)


@pytest.mark.benchmark(group="dependency-analysis")
@pytest.mark.parametrize(
    "schema",
    [
        BBCI_SCHEMA,
        VMWARE_SCHEMA,
        STRIPE_SCHEMA,
    ],
    ids=("bbci", "vmware", "stripe"),
)
def test_dependency_analysis(benchmark, schema):
    benchmark(dependencies.analyze, schema)


@pytest.mark.benchmark(group="link-generation")
@pytest.mark.parametrize(
    "schema",
    [
        VMWARE_SCHEMA,
        STRIPE_SCHEMA,
    ],
    ids=("vmware", "stripe"),
)
def test_link_generation(benchmark, schema):
    graph = dependencies.analyze(schema)
    benchmark(lambda: list(graph.iter_links()))


def _load_from_file(loader, json_string):
    return loader(json_string, config=CONFIG)


@pytest.mark.benchmark(group="load-from-file")
@pytest.mark.parametrize(
    "raw_schema, loader",
    [
        (STRIPE, schemathesis.openapi.from_file),
        (UNIVERSE, schemathesis.graphql.from_file),
        (APPVEYOR, schemathesis.openapi.from_file),
    ],
    ids=("stripe", "universe", "appveyor"),
)
def test_load_from_file(benchmark, raw_schema, loader):
    serialized = json.dumps(raw_schema)
    benchmark(_load_from_file, loader, serialized)


@pytest.mark.benchmark(group="as-state-machine")
@pytest.mark.parametrize("raw_schema", [BBCI, VMWARE], ids=("bbci", "vmware"))
def test_as_state_machine(benchmark, raw_schema):
    def _build():
        schema = schemathesis.openapi.from_dict(deepclone(raw_schema))
        schema.as_state_machine()

    benchmark(_build)


WIDE_ONE_OF = {
    "openapi": "3.1.0",
    "info": {"title": "wide oneOf", "version": "1.0"},
    "paths": {
        "/p": {
            "post": {
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "oneOf": [
                                    {
                                        "type": "object",
                                        "properties": {"kind": {"const": f"k{index}"}, f"f{index}": {"type": "string"}},
                                    }
                                    for index in range(64)
                                ]
                            }
                        }
                    },
                },
                "responses": {"200": {"description": "OK"}},
            }
        }
    },
}


@pytest.mark.benchmark(group="wide-one-of-strategy")
def test_wide_one_of_strategy(benchmark):
    def _build():
        # Drop what a previous iteration memoized, so each one pays for a cold build.
        clear_all()
        operation = schemathesis.openapi.from_dict(deepclone(WIDE_ONE_OF))["/p"]["POST"]
        generate_many(operation.as_strategy(generation_mode=GenerationMode.POSITIVE), 3)

    benchmark(_build)
