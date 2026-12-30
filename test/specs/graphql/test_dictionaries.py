from __future__ import annotations

import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor

import graphql
import pytest

from schemathesis.config import ConfigError, SchemathesisConfig
from schemathesis.generation import GenerationMode
from schemathesis.generation.dictionaries import DictionaryDraw
from schemathesis.generation.feedback import FeedbackSources
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.meta import TestPhase
from schemathesis.hooks import HookContext
from schemathesis.python._constants.pool import ConstantEntry, ConstantsPool, Origin
from schemathesis.specs.graphql.dictionaries import resolve_bindings, substitute_dictionaries
from schemathesis.specs.graphql.schemas import graphql_cases
from test.utils import always_suggest, run_given

SDL = """
interface Media {
  title: String!
}

type Book implements Media {
  title: String!
}

type Magazine implements Media {
  title: String!
  issue: Int!
}

enum Genre {
  SCIFI
  FANTASY
}

type Author {
  name: String!
  books(limit: Int!, genre: String!): [Book!]!
}

input OrderInput {
  currency: String!
  quantity: Int!
  tags: [String!]
}

type Order {
  id: ID!
}

type Query {
  bookByTitle(title: String!): Book
  search(tags: [String!]!): [Book!]!
  authorByName(name: String!): Author
  rated(score: Float!, verified: Boolean!, genre: Genre!): [Book!]!
  media(title: String!): Media
}

type Mutation {
  createOrder(input: OrderInput!): Order!
  rateOrder(score: Float!): Order!
}
"""

TITLE_BINDING: dict = {
    "dictionaries": {"titles": {"values": ["Dune"]}},
    "parameters": {"Query.bookByTitle.title": {"dictionary": "titles"}},
}


def load(ctx, config: dict):
    return ctx.graphql.load_sdl(SDL, config=SchemathesisConfig.from_dict(config))


def collect_bodies(operation, *, mode=GenerationMode.POSITIVE, max_examples=10, containing=""):
    bodies = [case.body for case in generate_many(operation.as_strategy(generation_mode=mode), max_examples)]
    return [body for body in bodies if containing in body]


@pytest.mark.parametrize(
    ("config", "root", "field", "expected", "containing"),
    [
        (
            {
                "dictionaries": {"titles": {"values": ["Dune", "Solaris"]}},
                "parameters": {"Query.bookByTitle.title": {"dictionary": "titles"}},
            },
            "Query",
            "bookByTitle",
            r'title: "(Dune|Solaris)"',
            "",
        ),
        (
            {
                "dictionaries": {"titles": {"values": ["Dune"]}},
                "parameters": {"*.*.title": {"dictionary": "titles"}},
            },
            "Query",
            "bookByTitle",
            r'title: "Dune"',
            "",
        ),
        (
            {
                "dictionaries": {"titles": {"values": ["Dune"]}},
                "parameters": {"Query.*.title": {"dictionary": "titles"}},
            },
            "Query",
            "bookByTitle",
            r'title: "Dune"',
            "",
        ),
        (
            {
                "dictionaries": {"currencies": {"values": ["USD", "EUR"]}},
                "parameters": {"Mutation.createOrder.input.currency": {"dictionary": "currencies"}},
            },
            "Mutation",
            "createOrder",
            r'currency: "(USD|EUR)"',
            "",
        ),
        (
            {
                "dictionaries": {"genres": {"values": ["scifi"]}},
                "parameters": {"Author.books.genre": {"dictionary": "genres"}},
            },
            "Query",
            "authorByName",
            r'genre: "scifi"',
            "genre:",
        ),
        (
            {
                "dictionaries": {"words": {"values": ["admin"]}},
                "generation": {"dictionaries": {"string": {"dictionary": "words", "probability": 1.0}}},
            },
            "Query",
            "bookByTitle",
            r'title: "admin"',
            "",
        ),
        (
            {
                "dictionaries": {"specific": {"values": ["Dune"]}, "generic": {"values": ["Solaris"]}},
                "parameters": {
                    "*.*.title": {"dictionary": "generic"},
                    "Query.bookByTitle.title": {"dictionary": "specific"},
                },
            },
            "Query",
            "bookByTitle",
            r'title: "Dune"',
            "",
        ),
        (
            {
                "dictionaries": {"titles": {"values": ["Dune"]}},
                "parameters": {
                    "api_version": "v2",
                    "query.q": {"dictionary": "titles"},
                    "Query.bookByTitle.title": {"dictionary": "titles"},
                },
            },
            "Query",
            "bookByTitle",
            r'title: "Dune"',
            "",
        ),
        (
            {
                "dictionaries": {"scores": {"values": ["1.5", "inf", "nope"]}},
                "parameters": {"Query.rated.score": {"dictionary": "scores"}},
            },
            "Query",
            "rated",
            r"score: 1\.5",
            "",
        ),
        (
            {
                "dictionaries": {"titles": {"values": ["Dune"]}},
                "parameters": {"Query.media.title": {"dictionary": "titles"}},
            },
            "Query",
            "media",
            r'media\(title: "Dune"\)',
            "... on ",
        ),
    ],
    ids=[
        "argument-key",
        "type-and-field-wildcard",
        "field-wildcard",
        "input-object-path",
        "nested-field-argument",
        "type-wide-binding",
        "specific-beats-wildcard",
        "location-shaped-keys-ignored",
        "float-argument",
        "interface-returning-field",
    ],
)
@pytest.mark.hypothesis_nested
def test_binding_fills_argument(ctx, config, root, field, expected, containing):
    bodies = collect_bodies(load(ctx, config)[root][field], containing=containing)
    assert bodies and all(re.search(expected, body) for body in bodies)


@pytest.mark.hypothesis_nested
def test_every_list_element_is_filled(ctx):
    schema = load(
        ctx,
        {
            "dictionaries": {"tags": {"values": ["sale"]}},
            "parameters": {"Query.search.tags[*]": {"dictionary": "tags"}},
        },
    )
    bodies = collect_bodies(schema["Query"]["search"])
    assert bodies and all(set(re.findall(r'"[^"]*"', body)) <= {'"sale"'} for body in bodies)


@pytest.mark.parametrize(
    ("config", "root", "field", "forbidden", "containing", "mode"),
    [
        (
            {
                "dictionaries": {"words": {"values": ["not-a-number"]}},
                "parameters": {"Author.books.limit": {"dictionary": "words"}},
            },
            "Query",
            "authorByName",
            "not-a-number",
            "limit:",
            GenerationMode.POSITIVE,
        ),
        (
            {
                "dictionaries": {"tags": {"values": ["sale"]}},
                "parameters": {"Query.search.tags": {"dictionary": "tags"}},
            },
            "Query",
            "search",
            "sale",
            "",
            GenerationMode.POSITIVE,
        ),
        (TITLE_BINDING, "Query", "bookByTitle", 'title: "Dune"', "", GenerationMode.NEGATIVE),
    ],
    ids=["entries-not-matching-scalar-type", "list-without-element-wildcard", "negative-mode"],
)
@pytest.mark.hypothesis_nested
def test_binding_leaves_argument_alone(ctx, config, root, field, forbidden, containing, mode):
    bodies = collect_bodies(load(ctx, config)[root][field], mode=mode, containing=containing)
    assert bodies and all(forbidden not in body for body in bodies)


@pytest.mark.parametrize(
    "expected",
    [r"verified: (true|false)", r"genre: (SCIFI|FANTASY)\b"],
    ids=["boolean", "enum"],
)
@pytest.mark.hypothesis_nested
def test_unsupported_scalar_kinds_keep_generated_values(ctx, expected):
    schema = load(
        ctx,
        {
            "dictionaries": {"words": {"values": ["SCIFI"]}},
            "generation": {"dictionaries": {"string": {"dictionary": "words", "probability": 1.0}}},
            "parameters": {"Query.rated.verified": {"dictionary": "words"}},
        },
    )
    bodies = collect_bodies(schema["Query"]["rated"])
    assert bodies and all(re.search(expected, body) for body in bodies)


def substitute(schema, query, *, root="Query", field="bookByTitle"):
    operation = schema[root][field]
    generation = schema.config.generation_for(operation=operation, phase="fuzzing")
    _, draws = substitute_dictionaries(
        operation_node=graphql.parse(query).definitions[0],
        client_schema=schema.client_schema,
        bindings=resolve_bindings(operation, generation),
        operation_label=operation.label,
        random=random.Random(0),
    )
    return draws


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ('{ bookByTitle(title: "x") { ... on Book { title } } }', ["Dune"]),
        ('{ bookByTitle(title: "x") { __typename } }', ["Dune"]),
        ('{ bookByTitle(title: "x") { title } }', ["Dune"]),
        ('subscription { bookByTitle(title: "x") { title } }', []),
    ],
    ids=["inline-fragment", "meta-field", "plain-field", "subscription-root"],
)
def test_substitution_across_selection_shapes(ctx, query, expected):
    assert [draw.value for draw in substitute(load(ctx, TITLE_BINDING), query)] == expected


def _draw(dictionary, value, parameter_name, body_path, *, entry_index=0, source_kind="values", source_path=None):
    return DictionaryDraw(
        dictionary=dictionary,
        source_kind=source_kind,
        source_path=source_path,
        entry_index=entry_index,
        operation_label="Mutation.createOrder",
        parameter_location="body",
        parameter_name=parameter_name,
        value=value,
        matches_schema=True,
        body_path=body_path,
    )


def substitute_printed(ctx, config, query, *, root="Mutation", field="createOrder"):
    schema = load(ctx, config)
    operation = schema[root][field]
    node, draws = substitute_dictionaries(
        operation_node=graphql.parse(query).definitions[0],
        client_schema=schema.client_schema,
        bindings=resolve_bindings(operation, schema.config.generation_for(operation=operation, phase="fuzzing")),
        operation_label=operation.label,
        random=random.Random(0),
    )
    return graphql.print_ast(node), draws


def test_substitution_fills_list_elements_inside_input_objects(ctx, tmp_path):
    tags = tmp_path / "tags.dict"
    tags.write_text('"sale"\n')
    config = {
        "dictionaries": {"tags": {"from-file": str(tags)}, "quantities": {"values": [5, 2**31]}},
        "parameters": {
            "Mutation.createOrder.input.tags[*]": {"dictionary": "tags"},
            "Mutation.createOrder.input.quantity": {"dictionary": "quantities"},
        },
    }
    query = (
        'mutation { ... on Mutation { createOrder(input: {currency: "x", quantity: 1}) { id } } __typename '
        'createOrder(input: {currency: "x", quantity: 1, tags: ["a", "b"]}) { id } }'
    )
    printed, draws = substitute_printed(ctx, config, query)
    assert printed == graphql.print_ast(
        graphql.parse(
            'mutation { ... on Mutation { createOrder(input: {currency: "x", quantity: 1}) { id } } __typename '
            'createOrder(input: {currency: "x", quantity: 5, tags: ["sale", "sale"]}) { id } }'
        )
    )
    file_draw = _draw("tags", "sale", "tags", "/createOrder/input/tags", source_kind="from-file", source_path=str(tags))
    assert draws == [
        _draw("quantities", 5, "quantity", "/createOrder/input/quantity"),
        file_draw,
        file_draw,
    ]


@pytest.mark.parametrize(
    ("config", "query", "field"),
    [
        (
            {
                "dictionaries": {"currencies": {"values": ["USD"]}},
                "parameters": {"Mutation.createOrder.input.currency": {"dictionary": "currencies"}},
            },
            "mutation { createOrder(input: null) { id } }",
            "createOrder",
        ),
        (
            {
                "dictionaries": {"tags": {"values": ["sale"]}},
                "parameters": {"Mutation.createOrder.input.tags[*]": {"dictionary": "tags"}},
            },
            'mutation { createOrder(input: {currency: "x", quantity: 1, tags: null}) { id } }',
            "createOrder",
        ),
        (
            {
                "dictionaries": {"scores": {"values": [10**400]}},
                "parameters": {"Mutation.rateOrder.score": {"dictionary": "scores"}},
            },
            "mutation { rateOrder(score: 1.0) { id } }",
            "rateOrder",
        ),
    ],
    ids=["null-input-object", "null-list", "float-overflowing-entry"],
)
def test_substitution_keeps_literals_without_a_fitting_entry(ctx, config, query, field):
    assert substitute_printed(ctx, config, query, field=field) == (graphql.print_ast(graphql.parse(query)), [])


@pytest.mark.hypothesis_nested
def test_draw_provenance_attached(ctx):
    schema = load(ctx, TITLE_BINDING)
    draws = []

    @run_given(case=schema["Query"]["bookByTitle"].as_strategy(), max_examples=5, derandomize=True)
    def run(case):
        draws.extend(case._meta.dictionary_draws)

    assert draws and set(draws) == {
        DictionaryDraw(
            dictionary="titles",
            source_kind="values",
            source_path=None,
            entry_index=0,
            operation_label="Query.bookByTitle",
            parameter_location="body",
            parameter_name="title",
            value="Dune",
            matches_schema=True,
            body_path="/bookByTitle/title",
        )
    }


@pytest.mark.hypothesis_nested
def test_no_dictionaries_configured_is_a_no_op(ctx):
    schema = load(ctx, {})
    draws = []

    @run_given(case=schema["Query"]["bookByTitle"].as_strategy(), max_examples=5, derandomize=True)
    def run(case):
        draws.extend(case._meta.dictionary_draws)

    assert draws == []


@pytest.mark.hypothesis_nested
def test_probability_below_one_leaves_some_values_alone(ctx):
    schema = load(
        ctx,
        {
            "dictionaries": {"titles": {"values": ["Dune"]}},
            "parameters": {"Query.bookByTitle.title": {"dictionary": "titles", "probability": 0.5}},
        },
    )
    bodies = collect_bodies(schema["Query"]["bookByTitle"], max_examples=30)
    assert any('title: "Dune"' in body for body in bodies)
    assert any('title: "Dune"' not in body for body in bodies)


@pytest.mark.hypothesis_nested
def test_binding_applies_in_stateful_phase(ctx):
    schema = load(ctx, TITLE_BINDING)
    bodies = [
        case.body
        for case in generate_many(graphql_cases(operation=schema["Query"]["bookByTitle"], phase=TestPhase.STATEFUL), 5)
    ]
    assert bodies and all('title: "Dune"' in body for body in bodies)


@pytest.mark.hypothesis_nested
def test_dictionary_entry_survives_the_constants_pool(ctx):
    schema = load(ctx, TITLE_BINDING)
    pool = ConstantsPool()
    pool.add(ConstantEntry(value="HARVESTED", type="string", origins=(Origin(source="s", module="m", adapter=None),)))
    bodies = [
        case.body
        for case in generate_many(
            graphql_cases(
                operation=schema["Query"]["bookByTitle"], feedback=FeedbackSources(constants_value_source=pool)
            ),
            20,
        )
    ]
    assert bodies and all('title: "Dune"' in body for body in bodies)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("quer.q", "unknown location prefix"),
        ("Query.bookByTitle.", re.escape("must be `<Type>.<field>.<argument>`")),
        ("Query.book-by-title.title", "Invalid segment"),
        ("Query.bookByTitle.tags[1]", re.escape("Only `[*]` is supported")),
        ("Query.bookByTitle.'title'", "Invalid segment `'title'`"),
    ],
    ids=["two-segment-typo", "trailing-dot", "invalid-name", "positional-index", "quoted-name"],
)
def test_invalid_binding_keys(key, expected):
    with pytest.raises(ConfigError, match=expected):
        SchemathesisConfig.from_dict(
            {"dictionaries": {"d": {"values": ["x"]}}, "parameters": {key: {"dictionary": "d"}}}
        )


def test_suggested_values_fill_arguments(ctx):
    operation = load(ctx, {})["Query"]["bookByTitle"]
    always_suggest(operation, {"const": "Dune"}, parameter="Query.bookByTitle.title")
    assert collect_bodies(operation, max_examples=5, containing='title: "Dune"')


def test_suggested_schemas_fill_arguments(ctx):
    operation = load(ctx, {})["Query"]["bookByTitle"]
    always_suggest(operation, {"type": "string", "pattern": "^VC-[0-9]{2}$"}, parameter="Query.bookByTitle.title")
    bodies = collect_bodies(operation, max_examples=10)
    assert len(set(bodies)) > 1 and all(re.search(r'title: "VC-[0-9]{2}"', body) for body in bodies)


def test_suggested_schema_draws_keep_the_value_sent(ctx):
    operation = load(ctx, {})["Query"]["bookByTitle"]
    always_suggest(operation, {"const": "Emma"}, parameter="Query.bookByTitle.title")
    cases = generate_many(operation.as_strategy(), 5)
    assert {draw.value for case in cases for draw in case._meta.dictionary_draws} == {"Emma"}


def test_suggested_schemas_and_values_share_an_argument(ctx):
    operation = load(ctx, {})["Query"]["bookByTitle"]
    always_suggest(operation, {"const": "Dune"}, {"const": "Emma"}, parameter="Query.bookByTitle.title")
    bodies = collect_bodies(operation, max_examples=30)
    assert {re.search(r'title: "(\w+)"', body).group(1) for body in bodies} == {"Dune", "Emma"}


@pytest.mark.parametrize(
    "suggested",
    [
        {"type": "string", "pattern": "^[a-z]{3}$"},
        {"type": "array", "items": {"type": "integer"}},
        {"type": "boolean"},
        {"type": "string", "minLength": 5, "maxLength": 1},
        {"type": "string", "pattern": "["},
    ],
    ids=["text-for-a-number", "array", "boolean", "no-values", "unusable-pattern"],
)
def test_suggested_schema_value_that_does_not_fit_the_argument_is_not_sent(ctx, suggested):
    operation = load(ctx, {})["Query"]["rated"]
    always_suggest(operation, suggested, parameter="Query.rated.score")
    cases = generate_many(operation.as_strategy(), 10)
    assert not any(case._meta.dictionary_draws for case in cases)


def test_values_suggested_after_generation_started_fill_arguments(ctx):
    operation = load(ctx, {})["Query"]["bookByTitle"]
    before = collect_bodies(operation, max_examples=5, containing='title: "Dune"')
    always_suggest(operation, {"const": "Dune"}, parameter="Query.bookByTitle.title")
    assert not before and collect_bodies(operation, max_examples=5, containing='title: "Dune"')


# An early first case and a short switch interval let reads overlap with suggestions on regular Python builds too.
def test_values_suggested_while_another_worker_generates_cases(ctx):
    operation = load(ctx, {})["Query"]["bookByTitle"]

    def suggest():
        for index in range(5_000):
            HookContext(operation=operation).suggest({"const": "Dune"}, parameter=f"Query.bookByTitle.argument{index}")

    generate_many(operation.as_strategy(), 1)
    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            suggestions = executor.submit(suggest)
            while not suggestions.done():
                generate_many(operation.as_strategy(), 1)
    finally:
        sys.setswitchinterval(switch_interval)
    suggestions.result()
