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
