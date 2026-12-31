from itertools import count

import pytest

import schemathesis
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis import setup
from schemathesis.generation.hypothesis.examples import generate_many
from tools.corpus.io import load_from_corpus

setup()


def _load_operation(corpus_name, schema_file, path, method):
    schema_dict = load_from_corpus(schema_file, corpus_name)
    schema = schemathesis.openapi.from_dict(schema_dict)
    schema.config.phases.update(phases=["fuzzing"])
    return schema[path][method]


STRIPE_POST_OPERATION = _load_operation("openapi-3.0", "stripe.com/2022-11-15.json", "/v1/payment_intents", "POST")
OPENAI_CHAT_OPERATION = _load_operation("openapi-3.1", "openai.com/2.3.0.json", "/chat/completions", "POST")


def _run_negative_benchmark(benchmark, operation):
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)

    benchmark(generate_many, strategy, 3)


@pytest.mark.benchmark(group="negative-strategy-large-spec")
def test_negative_strategy_large_spec(benchmark):
    _run_negative_benchmark(benchmark, STRIPE_POST_OPERATION)


@pytest.mark.benchmark(group="negative-strategy-openai-chat")
def test_negative_strategy_openai_chat(benchmark):
    _run_negative_benchmark(benchmark, OPENAI_CHAT_OPERATION)


_schema_numbers = count()


def _load_operation_with_many_required_properties():
    # Built strategies are cached by schema, so every round needs property names that were not used before.
    number = next(_schema_numbers)
    names = [f"field_{number}_{index}" for index in range(300)]
    body = {"type": "object", "properties": {name: {"type": "string"} for name in names}, "required": names}
    schema = schemathesis.openapi.from_dict(
        {
            "openapi": "3.0.2",
            "info": {"title": "Test", "version": "1.0"},
            "paths": {
                "/items": {
                    "post": {
                        "requestBody": {"required": True, "content": {"application/json": {"schema": body}}},
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        }
    )
    return (schema["/items"]["POST"],), {}


@pytest.mark.benchmark(group="negative-strategy-many-required-properties")
def test_negative_strategy_many_required_properties(benchmark):
    def _generate(operation):
        generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 3)

    benchmark.pedantic(_generate, setup=_load_operation_with_many_required_properties)
