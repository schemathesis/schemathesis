from __future__ import annotations

import re

import flask
import pytest
from hypothesis import Phase
from hypothesis import strategies as st

from schemathesis.config import ConfigError, SchemathesisConfig
from schemathesis.config._dictionaries import EntrySchema
from schemathesis.core.error_feedback import ErrorFeedbackStore, Observation, ObservationKind
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation import GenerationMode
from schemathesis.generation.dictionaries import (
    DictionaryDraw,
    build_dictionary_overlay_strategy,
    resolve_parameter_bindings,
)
from schemathesis.generation.feedback import FeedbackSources
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.value import GeneratedValue
from schemathesis.hooks import HookContext
from schemathesis.resources import SemanticDraw
from schemathesis.transport.serialization import contains_binary
from test.specs.openapi.coverage.helpers import collect_cases
from test.utils import always_suggest, run_given, shared_branches


def _load_schema_with_dictionaries(ctx, config: dict, paths: dict, **kwargs):
    return ctx.openapi.load_schema(paths, config=SchemathesisConfig.from_dict(config), **kwargs)


_PATHS_ONE_STRING = {
    "/items": {
        "get": {
            "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
            "responses": {"200": {"description": "OK"}},
        }
    }
}


@pytest.mark.hypothesis_nested
def test_probability_one_always_substitutes(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"edge": {"values": ["admin", "root", "' OR 1=1--"]}},
            "generation": {"dictionaries": {"string": {"dictionary": "edge", "probability": 1.0}}},
        },
        _PATHS_ONE_STRING,
    )
    operation = schema["/items"]["GET"]
    seen_substituted = []

    @run_given(case=operation.as_strategy(), max_examples=15, derandomize=True)
    def collect(case):
        q = case.query.get("q")
        if q is None:
            return
        seen_substituted.append(q)
        assert q in {"admin", "root", "' OR 1=1--"}

    assert seen_substituted, "no q values generated to verify"


@pytest.mark.hypothesis_nested
def test_dictionary_draw_provenance_attached(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"edge": {"values": ["payload"]}},
            "generation": {"dictionaries": {"string": {"dictionary": "edge", "probability": 1.0}}},
        },
        _PATHS_ONE_STRING,
    )
    operation = schema["/items"]["GET"]
    draws_seen = []

    @run_given(case=operation.as_strategy(), max_examples=5, derandomize=True)
    def collect(case):
        if case._meta is not None and case._meta.dictionary_draws:
            draws_seen.extend(case._meta.dictionary_draws)

    assert draws_seen and set(draws_seen) == {
        DictionaryDraw(
            dictionary="edge",
            source_kind="values",
            source_path=None,
            entry_index=0,
            operation_label="GET /items",
            parameter_location="query",
            parameter_name="q",
            value="payload",
            matches_schema=True,
        )
    }


@pytest.mark.hypothesis_nested
def test_parameter_binding_wins_over_type_wide(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {
                "broad": {"values": ["BROAD"]},
                "specific": {"values": ["SPECIFIC"]},
            },
            "generation": {"dictionaries": {"string": {"dictionary": "broad", "probability": 1.0}}},
            "parameters": {"query.q": {"dictionary": "specific"}},
        },
        _PATHS_ONE_STRING,
    )
    operation = schema["/items"]["GET"]
    values = set()

    @run_given(case=operation.as_strategy(), max_examples=15, derandomize=True)
    def collect(case):
        q = case.query.get("q")
        if q is not None:
            values.add(q)

    assert values == {"SPECIFIC"}


@pytest.mark.hypothesis_nested
def test_integer_eligibility_filters_string_values(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"mixed": {"values": ["1", "abc", "42"]}},
            "generation": {"dictionaries": {"integer": {"dictionary": "mixed", "probability": 1.0}}},
        },
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "n", {"type": "integer"}, required=None)],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items"]["GET"]
    dictionary_values = set()

    @run_given(case=operation.as_strategy(), max_examples=20, derandomize=True)
    def collect(case):
        if case._meta is None:
            return
        for draw in case._meta.dictionary_draws:
            dictionary_values.add(draw.value)

    assert dictionary_values, "no dictionary draws recorded"
    assert dictionary_values == {1, 42}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("entry", ["abc123", "a%40b"], ids=["plain", "percent-encoded"])
def test_positive_path_parameter_binding_does_not_break_serialization(ctx, entry):
    # Path quoting handles the values the dictionary overlay wraps, and entries go out as written, like path examples.
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"ids": {"values": [entry]}},
            "parameters": {"path.id": {"dictionary": "ids"}},
        },
        {
            "/items/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items/{id}"]["GET"]

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        assert case.path_parameters["id"] == entry


@pytest.mark.parametrize(
    ("schema", "binding", "make_cases"),
    [
        ({"type": "string"}, "cookie.id", lambda operation: collect_cases(operation, GenerationMode.POSITIVE)),
        ({"type": "string"}, "cookie.id", lambda operation: generate_many(operation.as_strategy(), 3)),
        (
            {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 1},
            "cookie.id[*]",
            lambda operation: generate_many(operation.as_strategy(), 3),
        ),
    ],
    ids=["coverage", "fuzzing", "fuzzing-items"],
)
def test_cookie_dictionary_entry_sent_as_written(ctx, schema, binding, make_cases):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [ctx.openapi.parameter("cookie", "id", schema)]}}}
    )
    sent = set()

    @app.route("/items")
    def items():
        sent.add(flask.request.headers.get("Cookie"))
        return ""

    config = SchemathesisConfig.from_dict(
        {
            "dictionaries": {"ids": {"values": ["a%3Bb"]}},
            "parameters": {binding: {"dictionary": "ids", "probability": 1.0}},
        }
    )
    operation = ctx.openapi.load_app_schema(app, config=config)["/items"]["GET"]
    for case in make_cases(operation):
        case.call()

    assert sent == {"id=a%3Bb"}


@pytest.mark.hypothesis_nested
def test_parameter_binding_forces_optional_parameter_present(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"edge": {"values": ["SENTINEL"]}},
            "parameters": {"query.q": {"dictionary": "edge"}},
        },
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"}, required=None)],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items"]["GET"]
    omissions = 0
    substitutions = 0

    @run_given(case=operation.as_strategy(), max_examples=20, derandomize=True)
    def collect(case):
        nonlocal omissions, substitutions
        if "q" not in case.query:
            omissions += 1
        elif case.query["q"] == "SENTINEL":
            substitutions += 1

    assert omissions == 0
    assert substitutions > 0


@pytest.mark.hypothesis_nested
def test_negative_mode_applies_dictionary_to_unmutated_parameters(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"short": {"values": ["ab"]}},
            "parameters": {"query.r": {"dictionary": "short"}},
        },
        {
            "/items": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "q", {"type": "string", "minLength": 5}, required=None),
                        ctx.openapi.parameter("query", "r", {"type": "string", "minLength": 5}, required=None),
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items"]["GET"]
    short_value_in_negative_case = False

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=30, derandomize=True)
    def collect(case):
        nonlocal short_value_in_negative_case
        if case._meta is None:
            return
        query_component = case._meta.components.get(ParameterLocation.QUERY)
        if query_component is None or query_component.mode != GenerationMode.NEGATIVE:
            return
        if case.query.get("r") == "ab":
            short_value_in_negative_case = True

    assert short_value_in_negative_case, (
        "expected schema-violating dictionary entry to fire on un-mutated parameter `r` "
        "while `q` had the negative mutation"
    )


@pytest.mark.hypothesis_nested
def test_negative_mode_keeps_case_negative_when_dictionary_overrides_only_mutation(ctx):
    # Dictionary overwrites the only mutated parameter; case must stay negative.
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"short": {"values": ["ab"]}},
            "parameters": {"query.q": {"dictionary": "short"}},
        },
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string", "minLength": 5})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items"]["GET"]
    invalid_draw_cases = 0

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=30, derandomize=True)
    def collect(case):
        nonlocal invalid_draw_cases
        if case._meta is None:
            return
        if any(not d.matches_schema for d in case._meta.dictionary_draws):
            invalid_draw_cases += 1
            assert case._meta.generation.mode is GenerationMode.NEGATIVE, (
                f"schema-invalid dictionary draw downgraded case to positive: query={case.query!r}"
            )

    assert invalid_draw_cases > 0, "scenario never produced a schema-invalid dictionary draw"


@pytest.mark.hypothesis_nested
def test_positive_mode_filters_out_schema_violating_entries(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"mixed": {"values": ["valid-string-long-enough", "ab"]}},
            "parameters": {"query.q": {"dictionary": "mixed"}},
        },
        {
            "/items": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "q", {"type": "string", "minLength": 5}, required=None)
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items"]["GET"]
    seen: set = set()

    @run_given(case=operation.as_strategy(), max_examples=15, derandomize=True)
    def collect(case):
        q = case.query.get("q")
        if q is not None:
            seen.add(q)

    assert seen == {"valid-string-long-enough"}


@pytest.mark.hypothesis_nested
def test_overlay_does_not_accept_schema_invalid_entries_when_schema_view_is_missing(ctx):
    # Missing parameter-schema view must keep dict entries out of positive-mode cases.
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"strs": {"values": ["c001"]}},
            "parameters": {"path.id": {"dictionary": "strs"}},
        },
        {
            "/items/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items/{id}"]["GET"]
    bindings = resolve_parameter_bindings(
        operation=operation,
        location=ParameterLocation.PATH,
        properties=operation.path_parameters.schema.get("properties", {}),
        generation_config=schema.config.generation,
    )
    overlay = build_dictionary_overlay_strategy(
        st.fixed_dictionaries({"id": st.just(42)}),
        bindings=bindings,
        operation_label=operation.label,
        parameter_location=ParameterLocation.PATH,
        schema_properties={},
        validator_cls=operation.schema.adapter.jsonschema_validator_cls,
        generation_mode=GenerationMode.POSITIVE,
    )
    leaked: list[DictionaryDraw] = []

    @run_given(value=overlay, max_examples=15, derandomize=True)
    def check(value):
        if isinstance(value, GeneratedValue):
            leaked.extend(value.dictionary_draws)

    assert not leaked, f"schema-invalid entries leaked into POSITIVE mode: {leaked}"


def _operation_with_mistyped_dictionary(ctx):
    # The dictionary holds strings, the parameter takes integers.
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"strs": {"values": ["c001"]}},
            "parameters": {"path.constraintId": {"dictionary": "strs"}},
        },
        {
            "/items/{constraintId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "constraintId", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    return schema["/items/{constraintId}"]["GET"]


@pytest.mark.hypothesis_nested
def test_unexpected_property_feedback_does_not_leak_invalid_dict_entries_into_positive(ctx):
    # Error feedback drops a parameter from the strategy schema while its binding stays, leaving no schema for it.
    operation = _operation_with_mistyped_dictionary(ctx)
    store = ErrorFeedbackStore()
    store.record(
        Observation(
            operation_label=operation.label,
            location=ParameterLocation.PATH,
            parameter_path=("constraintId",),
            kind=ObservationKind.UNEXPECTED_PROPERTY,
            raw_message="constraintId is not allowed",
        )
    )
    leaked: list[DictionaryDraw] = []

    @run_given(
        case=operation.as_strategy(feedback=FeedbackSources(error_feedback=store)), max_examples=20, derandomize=True
    )
    def collect(case):
        if case._meta is None:
            return
        for d in case._meta.dictionary_draws:
            if d.parameter_name == "constraintId" and d.matches_schema:
                leaked.append(d)

    assert not leaked, f"schema-invalid entries leaked into POSITIVE mode: {leaked}"


def test_resolve_parameter_bindings_respects_caller_provided_properties(ctx):
    # Bindings only cover parameters present in the caller-provided `properties` view.
    operation = _operation_with_mistyped_dictionary(ctx)
    assert (
        resolve_parameter_bindings(
            operation=operation,
            location=ParameterLocation.PATH,
            properties={},
            generation_config=operation.schema.config.generation,
        )
        == {}
    )


@pytest.mark.hypothesis_nested
def test_probability_below_one_takes_both_substitute_and_skip_branches(ctx):
    # With `probability=0.5`, both branches of the per-binding coin must fire across runs.
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"edge": {"values": ["X"]}},
            "parameters": {"query.q": {"dictionary": "edge", "probability": 0.5}},
        },
        _PATHS_ONE_STRING,
    )
    operation = schema["/items"]["GET"]
    substituted = 0
    skipped = 0

    # Every expected variant must appear at least once, which takes many draws.
    @run_given(case=operation.as_strategy(), max_examples=60, derandomize=True)
    def collect(case):
        nonlocal substituted, skipped
        if case._meta is None:
            return
        if case._meta.dictionary_draws:
            substituted += 1
        else:
            skipped += 1

    assert substituted > 0 and skipped > 0, f"coin never took both paths: substituted={substituted}, skipped={skipped}"


@pytest.mark.hypothesis_nested
def test_overlay_overrides_prior_semantic_substitution(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"edge": {"values": ["DICT"]}},
            "parameters": {"query.q": {"dictionary": "edge"}},
        },
        _PATHS_ONE_STRING,
    )
    operation = schema["/items"]["GET"]
    parameter_set = operation.query
    properties = parameter_set.schema.get("properties", {})
    bindings = resolve_parameter_bindings(
        operation=operation,
        location=ParameterLocation.QUERY,
        properties=properties,
        generation_config=schema.config.generation,
    )
    inner = st.just(
        GeneratedValue(
            value={"q": "SEMANTIC"},
            meta=None,
            pool_draws=(),
            semantic_draws=(
                SemanticDraw(
                    path=("q",),
                    type_token=None,
                    format_token=None,
                    pattern_hash=None,
                    normalized_name=None,
                    value="SEMANTIC",
                    source_operation=None,
                ),
            ),
            dictionary_draws=(),
        )
    )
    overlay = build_dictionary_overlay_strategy(
        inner,
        bindings=bindings,
        operation_label=operation.label,
        parameter_location=ParameterLocation.QUERY,
        schema_properties=properties,
        validator_cls=operation.schema.adapter.jsonschema_validator_cls,
        generation_mode=GenerationMode.POSITIVE,
    )

    @run_given(value=overlay, max_examples=10, derandomize=True)
    def check(value):
        assert value.value["q"] == "DICT"


def _path_with_body(body_schema: dict) -> dict:
    body = {"required": True, "content": {"application/json": {"schema": body_schema}}}
    return {"/items": {"post": {"requestBody": body}}}


@pytest.mark.hypothesis_nested
def test_body_binding_top_level_field(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"cc": {"values": ["1234-5678-9012-3456"]}},
            "parameters": {"body.ccNumber": {"dictionary": "cc"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {"ccNumber": {"type": "string"}, "name": {"type": "string"}},
                "required": ["ccNumber"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    seen_values: set[str] = set()

    seen_values.update(case.body.get("ccNumber") for case in generate_many(operation.as_strategy(), 15))
    assert seen_values == {"1234-5678-9012-3456"}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("combinator", ["oneOf", "anyOf", "allOf"])
def test_body_binding_field_under_combinator(ctx, combinator):
    object_schema = {
        "type": "object",
        "properties": {"region": {"type": "string"}},
        "required": ["region"],
    }
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"region": {"values": ["DE", "GB", "US"]}},
            "parameters": {"body.region": {"dictionary": "region"}},
        },
        _path_with_body({combinator: [object_schema]}),
    )
    operation = schema["/items"]["POST"]
    seen: set[str] = set()

    # 20: ten draws leave one of the three values out on some seeds.
    seen.update(
        case.body.get("region") if isinstance(case.body, dict) else None
        for case in generate_many(operation.as_strategy(), 20)
    )
    assert seen == {"DE", "GB", "US"}


@pytest.mark.hypothesis_nested
def test_body_binding_field_under_conditional(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"region": {"values": ["DE", "GB", "US"]}},
            "parameters": {"body.region": {"dictionary": "region"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {"kind": {"const": "x"}},
                "required": ["kind"],
                "if": {"properties": {"kind": {"const": "x"}}},
                "then": {"properties": {"region": {"type": "string"}}, "required": ["region"]},
            }
        ),
    )
    operation = schema["/items"]["POST"]
    seen: set[str] = set()

    seen.update(
        case.body.get("region") if isinstance(case.body, dict) else None
        for case in generate_many(operation.as_strategy(), 10)
    )
    assert seen == {"DE", "GB", "US"}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("root_is_ref", [False, True], ids=["inline-root", "ref-root"])
def test_body_binding_field_behind_ref(ctx, root_is_ref):
    body_schema = {
        "type": "object",
        "properties": {"emission_factor": {"$ref": "#/components/schemas/Selector"}},
        "required": ["emission_factor"],
    }
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"region": {"values": ["DE", "GB", "US"]}},
            "parameters": {"body.emission_factor.region": {"dictionary": "region"}},
        },
        _path_with_body({"$ref": "#/components/schemas/Body"} if root_is_ref else body_schema),
        components={
            "schemas": {
                "Body": body_schema,
                "Selector": {
                    "oneOf": [
                        {"type": "object", "properties": {"region": {"type": "string"}}, "required": ["region"]},
                    ]
                },
            }
        },
    )
    operation = schema["/items"]["POST"]
    seen: set[str] = set()

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        emission_factor = case.body.get("emission_factor") if isinstance(case.body, dict) else None
        seen.add(emission_factor.get("region") if isinstance(emission_factor, dict) else None)

    assert seen == {"DE", "GB", "US"}


@pytest.mark.hypothesis_nested
def test_body_binding_nested_field(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"emails": {"values": ["x@y.com"]}},
            "parameters": {"body.user.email": {"dictionary": "emails"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {
                    "user": {
                        "type": "object",
                        "properties": {"email": {"type": "string"}},
                        "required": ["email"],
                    }
                },
                "required": ["user"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    seen: set[str] = set()

    seen.update(case.body.get("user", {}).get("email") for case in generate_many(operation.as_strategy(), 10))
    assert seen == {"x@y.com"}


@pytest.mark.hypothesis_nested
def test_body_binding_array_wildcard(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"names": {"values": ["widget"]}},
            "parameters": {"body.items[*].name": {"dictionary": "names"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        },
                    }
                },
                "required": ["items"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    elements_with_widget = 0
    total_elements = 0

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        nonlocal elements_with_widget, total_elements
        for item in case.body.get("items", []):
            total_elements += 1
            if item.get("name") == "widget":
                elements_with_widget += 1

    assert total_elements > 0 and elements_with_widget == total_elements


@pytest.mark.hypothesis_nested
def test_body_binding_top_level_array(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"tags": {"values": ["alpha"]}},
            "parameters": {"body.[*]": {"dictionary": "tags"}},
        },
        _path_with_body(
            {"type": "array", "minItems": 1, "items": {"type": "string"}},
        ),
    )
    operation = schema["/items"]["POST"]
    elements_seen = 0
    elements_with_alpha = 0

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        nonlocal elements_seen, elements_with_alpha
        for item in case.body or []:
            elements_seen += 1
            if item == "alpha":
                elements_with_alpha += 1

    assert elements_seen > 0 and elements_with_alpha == elements_seen


@pytest.mark.parametrize(
    ("location", "name", "attribute"),
    [("query", "site_ids[]", "query"), ("header", "X-Site-Ids", "headers"), ("cookie", "site_ids", "cookies")],
    ids=["query", "header", "cookie"],
)
def test_parameter_items_binding_fills_every_item(ctx, location, name, attribute):
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"sites": {"values": [7]}}, "parameters": {f"{location}.{name}[*]": {"dictionary": "sites"}}},
        {
            "/sites": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter(
                            location, name, {"type": "array", "minItems": 1, "items": {"type": "integer"}}
                        )
                    ]
                }
            }
        },
    )
    cases = generate_many(schema["/sites"]["GET"].as_strategy(), 10)
    assert {number for case in cases for number in re.findall(r"-?\d+", str(getattr(case, attribute)[name]))} == {"7"}
    assert {draw for case in cases for draw in case._meta.dictionary_draws} == {
        DictionaryDraw(
            dictionary="sites",
            source_kind="values",
            source_path=None,
            entry_index=0,
            operation_label="GET /sites",
            parameter_location=location,
            parameter_name=name,
            value=7,
            matches_schema=True,
            body_path=f"/{name}/*",
        )
    }


def test_parameter_items_binding_skips_non_array_parameter(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"sites": {"values": [7]}}, "parameters": {"query.site_ids[*]": {"dictionary": "sites"}}},
        {"/sites": {"get": {"parameters": [ctx.openapi.parameter("query", "site_ids", {"type": "integer"})]}}},
    )
    cases = generate_many(schema["/sites"]["GET"].as_strategy(), 10)
    assert [draw for case in cases for draw in case._meta.dictionary_draws] == []


_UNIQUE_STRINGS = {"type": "array", "minItems": 3, "uniqueItems": True, "items": {"type": "string"}}


def _ids_body(ids: dict) -> dict:
    return {"type": "object", "properties": {"ids": ids}, "required": ["ids"]}


def _invalid_bodies_and_drawn_values(operation):
    invalid = []
    drawn = set()

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        if not operation.body[0].is_valid(case.body):
            invalid.append(case.body)
        if case._meta is not None:
            drawn.update(draw.value for draw in case._meta.dictionary_draws)

    return invalid, drawn


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("key", "body_schema", "version"),
    [
        ("body.ids[*]", _ids_body(_UNIQUE_STRINGS), "3.0.2"),
        ("body.[*]", _UNIQUE_STRINGS, "3.0.2"),
        ("body.ids[*]", _ids_body({"$ref": "#/components/schemas/UniqueStrings"}), "3.0.2"),
        (
            "body.ids[*]",
            _ids_body({"$ref": "#/components/schemas/Strings", "uniqueItems": True, "minItems": 3}),
            "3.1.0",
        ),
        (
            "body.ids[*]",
            _ids_body({"allOf": [{"$ref": "#/components/schemas/Strings"}, {"uniqueItems": True, "minItems": 3}]}),
            "3.0.2",
        ),
        (
            "body.ids[*]",
            _ids_body({"allOf": [{"$ref": "#/components/schemas/Strings"}, {"$ref": "#/components/schemas/Unique"}]}),
            "3.0.2",
        ),
        (
            "body.ids[*]",
            _ids_body(
                {
                    "allOf": [
                        {"$ref": "#/components/schemas/Strings"},
                        {"allOf": [{"$ref": "#/components/schemas/Unique"}]},
                    ]
                }
            ),
            "3.1.0",
        ),
        ("body.ids[*]", _ids_body({**_UNIQUE_STRINGS, "nullable": True}), "3.0.2"),
        (
            "body.ids[*]",
            _ids_body(
                {"type": "array", "minItems": 3, "maxItems": 3, "uniqueItems": True, "items": {"enum": list("abc")}}
            ),
            "3.0.2",
        ),
        (
            "body.items[*].id",
            {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 3,
                        "maxItems": 3,
                        "uniqueItems": True,
                        "items": {
                            "type": "object",
                            "properties": {"id": {"enum": list("abc")}},
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                    }
                },
                "required": ["items"],
            },
            "3.0.2",
        ),
        (
            "body.groups[*].ids[*]",
            {
                "type": "object",
                "properties": {
                    "groups": {"type": "array", "minItems": 1, "items": _ids_body(_UNIQUE_STRINGS)},
                },
                "required": ["groups"],
            },
            "3.0.2",
        ),
    ],
    ids=[
        "array-items",
        "top-level-array",
        "array-behind-ref",
        "ref-sibling",
        "all-of-sibling",
        "all-of-sibling-ref",
        "nested-all-of-sibling-ref",
        "nullable",
        "enum-items",
        "object-items",
        "nested-array",
    ],
)
def test_body_binding_keeps_unique_items_distinct(ctx, key, body_schema, version):
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"ids": {"values": ["a", "b"]}}, "parameters": {key: {"dictionary": "ids"}}},
        _path_with_body(body_schema),
        version=version,
        components={
            "schemas": {
                "UniqueStrings": _UNIQUE_STRINGS,
                "Strings": {"type": "array", "items": {"type": "string"}},
                "Unique": {"uniqueItems": True, "minItems": 3},
            }
        },
    )
    assert _invalid_bodies_and_drawn_values(schema["/items"]["POST"]) == ([], {"a", "b"})


_STRINGS = {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "string"}}


def _name_body(**keywords) -> dict:
    return {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"], **keywords}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("key", "body_schema", "version", "expected"),
    [
        ("body.ids[*]", _ids_body({**_STRINGS, "contains": {"const": "a"}}), "3.1.0", {"a", "b"}),
        (
            "body.ids[*]",
            _ids_body({**_STRINGS, "minItems": 2, "contains": {"const": "a"}, "maxContains": 1}),
            "3.1.0",
            {"a", "b"},
        ),
        ("body.ids[*]", _ids_body({"$ref": "#/components/schemas/Pairs"}), "3.0.2", {"a"}),
        (
            "body.ids[*]",
            {"allOf": [_ids_body(_STRINGS), {"properties": {"ids": {"contains": {"const": "a"}}}}]},
            "3.1.0",
            {"a", "b"},
        ),
        ("body.name", {"$ref": "#/components/schemas/Named"}, "3.0.2", {"a"}),
        ("body.name", _name_body(const={"name": "a"}), "3.1.0", {"a"}),
        ("body.name", _name_body(**{"not": {"properties": {"name": {"enum": ["b"]}}}}), "3.0.2", {"a"}),
        (
            "body.name",
            {
                "oneOf": [
                    _name_body(properties={"name": {"enum": ["a", "b"]}}),
                    _name_body(properties={"name": {"enum": ["b", "c"]}}),
                ]
            },
            "3.0.2",
            {"a"},
        ),
        (
            "body.name",
            _name_body(
                additionalProperties=False,
                **{"if": {"properties": {"name": {"const": "b"}}}, "then": {"required": ["extra"]}},
            ),
            "3.1.0",
            {"a"},
        ),
        (
            "body.name",
            _name_body(dependentSchemas={"name": {"properties": {"name": {"not": {"const": "b"}}}}}),
            "3.1.0",
            {"a"},
        ),
    ],
    ids=[
        "contains",
        "max-contains",
        "array-enum-behind-ref",
        "contains-in-all-of-root",
        "parent-enum-behind-root-ref",
        "parent-const",
        "not",
        "one-of",
        "if-then",
        "dependent-schemas",
    ],
)
def test_body_binding_keeps_whole_body_valid(ctx, key, body_schema, version, expected):
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"values": {"values": ["a", "b"]}}, "parameters": {key: {"dictionary": "values"}}},
        _path_with_body(body_schema),
        version=version,
        components={
            "schemas": {
                "Pairs": {**_STRINGS, "enum": [["a"], ["b", "c"]]},
                "Named": _name_body(enum=[{"name": "a"}, {"name": "c"}]),
            }
        },
    )
    assert _invalid_bodies_and_drawn_values(schema["/items"]["POST"]) == ([], expected)


@pytest.mark.hypothesis_nested
def test_negative_body_binding_keeps_body_invalid(ctx):
    # The field resolves to the first branch, so an entry failing it may still match the other one.
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"names": {"values": ["long", 5]}}, "parameters": {"body.name": {"dictionary": "names"}}},
        _path_with_body(
            {
                "anyOf": [
                    _name_body(properties={"name": {"type": "string", "maxLength": 1}}),
                    _name_body(properties={"name": {"type": "integer"}}),
                ]
            }
        ),
    )
    operation = schema["/items"]["POST"]
    valid = []
    drawn = set()

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=30, derandomize=True)
    def collect(case):
        if case._meta is None or not case._meta.dictionary_draws:
            return
        drawn.update(draw.value for draw in case._meta.dictionary_draws)
        if operation.body[0].is_valid(case.body):
            valid.append(case.body)

    assert (valid, drawn) == ([], {"long"})


@pytest.mark.hypothesis_nested
def test_negative_body_binding_keeps_entries_next_to_binary_fields(ctx):
    # Raw bytes can't be validated as part of the body, so the entry stays as drawn.
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"names": {"values": ["long"]}}, "parameters": {"body.name": {"dictionary": "names"}}},
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        _name_body(
                            properties={
                                "name": {"type": "string", "maxLength": 1},
                                "file": {"type": "string", "format": "binary"},
                            },
                            required=["name", "file"],
                        ),
                        media_type="multipart/form-data",
                    ),
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items"]["POST"]
    names = set()

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=30, derandomize=True)
    def collect(case):
        if case._meta is not None and case._meta.dictionary_draws and contains_binary(case.body):
            names.add(case.body["name"])

    assert names == {"long"}


@pytest.mark.hypothesis_nested
def test_body_binding_skipped_when_path_does_not_resolve(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"missing": {"values": ["X"]}},
            "parameters": {"body.notInSchema": {"dictionary": "missing"}},
        },
        _path_with_body({"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}),
    )
    operation = schema["/items"]["POST"]
    leaks = 0

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        nonlocal leaks
        if "notInSchema" in (case.body or {}):
            leaks += 1

    assert leaks == 0


def test_body_binding_invalid_syntax_rejected_at_config_load():
    with pytest.raises(ConfigError, match="Only `\\[\\*\\]` is supported"):
        SchemathesisConfig.from_dict(
            {
                "dictionaries": {"x": {"values": ["X"]}},
                "parameters": {"body.items[3]": {"dictionary": "x"}},
            }
        )


@pytest.mark.hypothesis_nested
def test_body_binding_draws_recorded_on_meta(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"cc": {"values": ["1234-5678-9012-3456"]}},
            "parameters": {"body.ccNumber": {"dictionary": "cc"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {"ccNumber": {"type": "string"}},
                "required": ["ccNumber"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    body_draws: list[DictionaryDraw] = []

    @run_given(case=operation.as_strategy(), max_examples=5, derandomize=True)
    def collect(case):
        if case._meta is None:
            return
        body_draws.extend(d for d in case._meta.dictionary_draws if d.body_path is not None)

    assert body_draws, "expected body_path-bearing draws on case._meta.dictionary_draws"
    assert all(d.body_path == "/ccNumber" and d.value == "1234-5678-9012-3456" for d in body_draws)


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(("key", "name"), [("and/or", "and/or"), ("'a.b/c'", "a.b/c")], ids=["plain", "quoted"])
def test_body_binding_field_with_a_slash_in_its_name(ctx, key, name):
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"words": {"values": ["both"]}}, "parameters": {f"body.{key}": {"dictionary": "words"}}},
        _path_with_body({"type": "object", "properties": {name: {"type": "string"}}, "required": [name]}),
    )
    for case in generate_many(schema["/items"]["POST"].as_strategy(), 5):
        assert case.body[name] == "both"
        assert [(draw.parameter_name, draw.value) for draw in case.meta.dictionary_draws] == [(name, "both")]


@pytest.mark.hypothesis_nested
def test_body_binding_true_subschema_accepts_entries(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"toks": {"values": ["sk-abc"]}},
            "parameters": {"body.token": {"dictionary": "toks"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {"token": True},
                "required": ["token"],
            }
        ),
        version="3.1.0",
    )
    operation = schema["/items"]["POST"]
    seen: list[DictionaryDraw] = []

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        if case._meta is None:
            return
        for draw_ in case._meta.dictionary_draws:
            if draw_.body_path == "/token":
                seen.append(draw_)

    assert seen, "no entries substituted into body.token (true subschema misclassified)"
    assert all(d.matches_schema for d in seen), "true subschema must classify entries as matches_schema=True"


@pytest.mark.hypothesis_nested
def test_body_binding_resolves_through_boolean_items(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"vals": {"values": ["seed"]}},
            "parameters": {"body.[*]": {"dictionary": "vals"}},
        },
        _path_with_body({"type": "array", "minItems": 1, "items": True}),
        version="3.1.0",
    )
    operation = schema["/items"]["POST"]
    elements_seen = 0
    elements_with_seed = 0

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        nonlocal elements_seen, elements_with_seed
        for item in case.body or []:
            elements_seen += 1
            if item == "seed":
                elements_with_seed += 1

    assert elements_seen > 0 and elements_with_seed == elements_seen


@pytest.mark.hypothesis_nested
def test_body_binding_drops_descendant_mutations_under_overwrite(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"users": {"values": ["override"]}},
            "parameters": {"body.user": {"dictionary": "users"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {
                    "user": {
                        "type": "object",
                        "properties": {"email": {"type": "string", "minLength": 5}},
                        "required": ["email"],
                    },
                    "sibling": {"type": "string", "minLength": 5},
                },
                "required": ["user", "sibling"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    overwrites_seen = 0
    saw_sibling_mutation = False

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=40, derandomize=True)
    def collect(case):
        nonlocal overwrites_seen, saw_sibling_mutation
        if case._meta is None:
            return
        overrides = [d for d in case._meta.dictionary_draws if d.body_path == "/user"]
        if not overrides:
            return
        overwrites_seen += 1
        for mutation in case._meta.phase.data.mutations:
            assert not (mutation.path and mutation.path[:1] == ("user",)), (
                f"mutation descendant of overwritten /user not dropped: path={mutation.path!r}"
            )
            if mutation.path and mutation.path[:1] == ("sibling",):
                saw_sibling_mutation = True

    assert overwrites_seen > 0, "scenario never produced a /user overwrite"
    assert saw_sibling_mutation, (
        "no sibling mutation observed in any overwrite case; absence-of-user-mutation could pass trivially"
    )


@pytest.mark.hypothesis_nested
def test_body_binding_probability_mixes_substituted_and_native(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"tokens": {"values": ["SENTINEL"]}},
            "parameters": {"body.token": {"dictionary": "tokens", "probability": 0.3}},
        },
        _path_with_body({"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"]}),
    )
    operation = schema["/items"]["POST"]
    substituted = 0
    native = 0

    @run_given(case=operation.as_strategy(), max_examples=40, derandomize=True)
    def collect(case):
        nonlocal substituted, native
        token = (case.body or {}).get("token")
        if token == "SENTINEL":
            substituted += 1
        elif token is not None:
            native += 1

    assert substituted > 0 and native > 0, f"probability 0.3 did not mix outcomes: subst={substituted}, native={native}"


@pytest.mark.hypothesis_nested
def test_operation_scoped_body_binding_applies(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"tokens": {"values": ["OPERATION-SCOPED"]}},
            "operations": [
                {
                    "include-name": "POST /items",
                    "parameters": {"body.token": {"dictionary": "tokens"}},
                }
            ],
        },
        _path_with_body({"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"]}),
    )
    operation = schema["/items"]["POST"]
    seen_values: set[str] = set()

    seen_values.update((case.body or {}).get("token") for case in generate_many(operation.as_strategy(), 10))
    assert "OPERATION-SCOPED" in seen_values


@pytest.mark.hypothesis_nested
def test_operation_scoped_body_binding_wins_over_global(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {
                "global": {"values": ["GLOBAL"]},
                "op": {"values": ["OPERATION"]},
            },
            "parameters": {"body.token": {"dictionary": "global"}},
            "operations": [
                {
                    "include-name": "POST /items",
                    "parameters": {"body.token": {"dictionary": "op"}},
                }
            ],
        },
        _path_with_body({"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"]}),
    )
    operation = schema["/items"]["POST"]
    seen_values: set[str] = set()

    seen_values.update((case.body or {}).get("token") for case in generate_many(operation.as_strategy(), 10))
    assert seen_values == {"OPERATION"}


@pytest.mark.hypothesis_nested
def test_body_binding_drops_indexed_mutation_under_wildcard_overwrite(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"replacements": {"values": ["ab"]}},
            "parameters": {"body.items[*]": {"dictionary": "replacements"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "minLength": 5},
                    },
                    "sibling": {"type": "string", "minLength": 5},
                },
                "required": ["items", "sibling"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    overwrites_seen = 0
    saw_sibling_mutation = False

    # The guard below is distributional, so a thin draw budget turns generator changes into CI failures.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=300, derandomize=True)
    def collect(case):
        nonlocal overwrites_seen, saw_sibling_mutation
        if case._meta is None:
            return
        if not any(draw.body_path == "/items/*" for draw in case._meta.dictionary_draws):
            return
        overwrites_seen += 1
        for mutation in case._meta.phase.data.mutations:
            assert not (
                len(mutation.path) >= 2 and mutation.path[0] == "items" and isinstance(mutation.path[1], int)
            ), f"indexed mutation under /items/* overwrite not dropped: path={mutation.path!r}"
            if mutation.path[:1] == ("sibling",):
                saw_sibling_mutation = True

    assert overwrites_seen > 0, "scenario never produced a /items/* overwrite"
    assert saw_sibling_mutation, (
        "no sibling mutation observed in any overwrite case; absence-of-items-mutation could pass trivially"
    )


@pytest.mark.hypothesis_nested
def test_body_binding_literal_and_non_body_keys_are_skipped(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"vals": {"values": ["DICT"]}},
            "parameters": {
                "query.q": {"dictionary": "vals"},
                "body.literal": "LITERAL",
                "body.token": {"dictionary": "vals"},
            },
        },
        {
            "/items": {
                "post": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"}, required=None)],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "token": {"type": "string"},
                                "literal": {"type": "string"},
                            },
                            "required": ["token"],
                        }
                    ),
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    operation = schema["/items"]["POST"]
    literal_applied_cases = 0
    token_dict_draws = 0
    bodies_seen = 0

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        nonlocal literal_applied_cases, token_dict_draws, bodies_seen
        if isinstance(case.body, dict):
            bodies_seen += 1
            if case.body.get("literal") == "LITERAL":
                literal_applied_cases += 1
        if case._meta is None:
            return
        token_dict_draws += sum(1 for d in case._meta.dictionary_draws if d.body_path == "/token")

    assert bodies_seen > 0
    assert literal_applied_cases == bodies_seen, "literal body override must apply to every case"
    assert token_dict_draws > 0, "dictionary binding on sibling body key did not fire"


@pytest.mark.hypothesis_nested
def test_body_binding_skipped_when_descending_through_non_object_schema(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"vals": {"values": ["X"]}},
            "parameters": {"body.token.deeper": {"dictionary": "vals"}},
        },
        _path_with_body({"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"]}),
    )
    operation = schema["/items"]["POST"]
    leaks = 0

    @run_given(case=operation.as_strategy(), max_examples=5, derandomize=True)
    def collect(case):
        nonlocal leaks
        token = (case.body or {}).get("token")
        if isinstance(token, dict) and "deeper" in token:
            leaks += 1

    assert leaks == 0


@pytest.mark.hypothesis_nested
def test_body_binding_skipped_when_wildcard_target_lacks_items(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"vals": {"values": ["SENTINEL_UNIQUE_VALUE_12345"]}},
            "parameters": {"body.tags[*]": {"dictionary": "vals"}},
        },
        _path_with_body({"type": "object", "properties": {"tags": {"type": "array"}}, "required": ["tags"]}),
    )
    operation = schema["/items"]["POST"]
    leaks = 0

    @run_given(case=operation.as_strategy(), max_examples=5, derandomize=True)
    def collect(case):
        nonlocal leaks
        for item in (case.body or {}).get("tags", []):
            if item == "SENTINEL_UNIQUE_VALUE_12345":
                leaks += 1

    assert leaks == 0


@pytest.mark.hypothesis_nested
def test_body_binding_returns_inner_when_all_entries_filtered(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"too_short": {"values": ["ab"]}},
            "parameters": {"body.token": {"dictionary": "too_short"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {"token": {"type": "string", "minLength": 5}},
                "required": ["token"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    body_draws = 0

    @run_given(case=operation.as_strategy(), max_examples=10, derandomize=True)
    def collect(case):
        nonlocal body_draws
        if case._meta is None:
            return
        body_draws += sum(1 for d in case._meta.dictionary_draws if d.body_path is not None)

    assert body_draws == 0


@pytest.mark.hypothesis_nested
def test_body_binding_keeps_mutation_when_path_does_not_match(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"users": {"values": ["ab"]}},
            "parameters": {"body.user": {"dictionary": "users"}},
        },
        _path_with_body(
            {
                "type": "object",
                "properties": {
                    "user": {"type": "string", "minLength": 5},
                    "tag": {"type": "string", "minLength": 5},
                },
                "required": ["user", "tag"],
            }
        ),
    )
    operation = schema["/items"]["POST"]
    saw_kept_mutation = False

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=40, derandomize=True)
    def collect(case):
        nonlocal saw_kept_mutation
        if case._meta is None:
            return
        body_overrides = [d for d in case._meta.dictionary_draws if d.body_path == "/user"]
        if not body_overrides:
            return
        for mutation in case._meta.phase.data.mutations:
            if mutation.path and mutation.path[0] == "tag":
                saw_kept_mutation = True

    assert saw_kept_mutation, "expected mutation on sibling field `tag` to be preserved when /user is overwritten"


@pytest.mark.hypothesis_nested
def test_body_binding_skipped_when_descending_past_boolean_leaf(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"vals": {"values": ["X"]}},
            "parameters": {"body.token.field": {"dictionary": "vals"}},
        },
        _path_with_body(
            {"type": "object", "properties": {"token": True}, "required": ["token"]},
        ),
        version="3.1.0",
    )
    operation = schema["/items"]["POST"]
    leaks = 0

    @run_given(case=operation.as_strategy(), max_examples=5, derandomize=True)
    def collect(case):
        nonlocal leaks
        token = (case.body or {}).get("token")
        if isinstance(token, dict) and "field" in token:
            leaks += 1

    assert leaks == 0


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    "schemas",
    [
        {"A": {"allOf": [{"$ref": "#/components/schemas/A"}]}},
        {"A": {"$ref": "#/components/schemas/Left0"}, **shared_branches("allOf", {"type": "object"})},
    ],
    ids=["self-reference", "shared-branches"],
)
def test_body_binding_skipped_for_undeclared_field(ctx, schemas):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"vals": {"values": ["X"]}},
            "parameters": {"body.a": {"dictionary": "vals"}},
        },
        _path_with_body({"$ref": "#/components/schemas/A"}),
        components={"schemas": schemas},
    )
    operation = schema["/items"]["POST"]
    leaks = 0

    @run_given(case=operation.as_strategy(), max_examples=5, derandomize=True)
    def collect(case):
        nonlocal leaks
        if isinstance(case.body, dict) and case.body.get("a") == "X":
            leaks += 1

    assert leaks == 0


def _queries(operation, max_examples=10):
    return [case.query.get("q") for case in generate_many(operation.as_strategy(), max_examples)]


def test_suggested_values_fill_parameters(ctx):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, {"const": "payload"}, parameter="query.q")
    assert set(_queries(operation)) <= {"payload", None} and "payload" in _queries(operation)


def test_configured_binding_wins_over_suggested_values(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"mine": {"values": ["configured"]}}, "parameters": {"query.q": {"dictionary": "mine"}}},
        _PATHS_ONE_STRING,
    )
    operation = schema["/items"]["GET"]
    always_suggest(operation, {"const": "payload"}, parameter="query.q")
    assert "payload" not in _queries(operation) and "configured" in _queries(operation)


@pytest.mark.parametrize(
    ("operation", "expected"),
    [(None, True), ("GET /items", True), ("GET /other", False)],
    ids=["every-operation", "this-operation", "another-operation"],
)
def test_suggested_values_apply_to_the_named_operation(ctx, operation, expected):
    schema = ctx.openapi.load_schema(_PATHS_ONE_STRING)
    schema.suggestions.add(
        [{"const": "payload"}], source="hooks", operation=operation, parameter="query.q", probability=1.0
    )
    assert ("payload" in _queries(schema["/items"]["GET"])) is expected


def test_values_suggested_after_generation_started_are_used(ctx):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    before = _queries(operation)
    always_suggest(operation, {"const": "payload"}, parameter="query.q")
    always_suggest(operation, {"const": "another"}, parameter="query.q")
    assert "payload" not in before and {"payload", "another"} <= set(_queries(operation, 30))


def test_suggested_values_fill_body_fields(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                    "additionalProperties": False,
                }
            ),
        },
    )
    always_suggest(operation, {"const": "payload"}, parameter="body.name")
    assert [case.body for case in generate_many(operation.as_strategy(), 5)] == [{"name": "payload"}] * 5


def test_configured_body_binding_wins_over_suggested_values(ctx):
    schema = _load_schema_with_dictionaries(
        ctx,
        {"dictionaries": {"mine": {"values": ["configured"]}}, "parameters": {"body.name": {"dictionary": "mine"}}},
        _path_with_body(_name_body(additionalProperties=False)),
    )
    operation = schema["/items"]["POST"]
    always_suggest(operation, {"const": "payload"}, parameter="body.name")
    assert [case.body for case in generate_many(operation.as_strategy(), 5)] == [{"name": "configured"}] * 5


_VOUCHER = {"type": "string", "pattern": "^VC-[0-9]{4}$"}
_ONE_VOUCHER = {"type": "string", "pattern": "^VC-7$"}
_ANY_VOUCHER = {"type": "string", "pattern": "^VC-[0-9]+$"}


def _one_query(schema: dict) -> dict:
    return {"parameters": [{"name": "q", "in": "query", "schema": schema}], "responses": {"200": {"description": "OK"}}}


def test_suggested_schemas_fill_parameters(ctx):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, _VOUCHER, parameter="query.q")
    queries = _queries(operation, max_examples=20)
    assert all(re.fullmatch("VC-[0-9]{4}", query) for query in queries) and len(set(queries)) > 1


def test_suggested_schemas_fill_parameters_of_other_types(ctx):
    operation = ctx.openapi.load_operation("GET /items", _one_query({"type": "integer"}))
    always_suggest(operation, {"type": "integer", "minimum": 999, "maximum": 1001}, parameter="query.q")
    assert set(_queries(operation, max_examples=30)) == {999, 1000, 1001}


def test_suggested_schemas_are_narrowed_to_the_declared_schema(ctx):
    operation = ctx.openapi.load_operation("GET /items", _one_query({"type": "string", "maxLength": 5}))
    always_suggest(operation, _ANY_VOUCHER, parameter="query.q")
    assert all(re.fullmatch("VC-[0-9]{1,2}", query) for query in _queries(operation, max_examples=20))


@pytest.mark.parametrize(
    ("suggestion", "value"), [({"const": "payload"}, "payload"), (_ONE_VOUCHER, "VC-7")], ids=["value", "schema"]
)
def test_suggested_draws_keep_their_source_and_the_value_sent(ctx, suggestion, value):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, suggestion, parameter="query.q")
    draws = {draw for case in generate_many(operation.as_strategy(), 5) for draw in case._meta.dictionary_draws}
    assert draws == {
        DictionaryDraw(
            dictionary="hooks",
            source_kind="suggestion",
            source_path=None,
            entry_index=0,
            operation_label="GET /items",
            parameter_location="query",
            parameter_name="q",
            value=value,
            matches_schema=True,
        )
    }


def test_suggested_schemas_and_values_share_a_parameter(ctx):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, {"const": "payload"}, _ONE_VOUCHER, parameter="query.q")
    assert set(_queries(operation, max_examples=30)) == {"payload", "VC-7"}


def test_equal_suggested_schemas_are_one_entry(ctx):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, {"type": "string", "pattern": "^VC-7$"}, parameter="query.q")
    always_suggest(operation, {"pattern": "^VC-7$", "type": "string"}, parameter="query.q")
    draws = {draw for case in generate_many(operation.as_strategy(), 10) for draw in case._meta.dictionary_draws}
    assert {draw.entry_index for draw in draws} == {0}


def test_suggested_schema_value_that_breaks_the_schema_is_not_sent_as_valid(ctx):
    operation = ctx.openapi.load_operation("GET /items", _one_query({"type": "string", "maxLength": 3}))
    always_suggest(operation, _VOUCHER, parameter="query.q")
    assert not any(query is not None and query.startswith("VC-") for query in _queries(operation, max_examples=20))


def test_suggested_schema_value_that_breaks_the_schema_is_sent_as_invalid(ctx):
    operation = ctx.openapi.load_operation("GET /items", _one_query({"type": "string", "maxLength": 3}))
    always_suggest(operation, _ONE_VOUCHER, parameter="query.q")
    cases = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 20)
    draws = {draw for case in cases for draw in case._meta.dictionary_draws}
    assert {(draw.value, draw.matches_schema) for draw in draws} == {("VC-7", False)}


@pytest.mark.parametrize(
    "suggested",
    [{"type": "string", "minLength": 5, "maxLength": 1}, {"type": "string", "pattern": "["}],
    ids=["no-values", "unusable-pattern"],
)
def test_suggested_schema_without_values_is_left_out(ctx, suggested):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, {"const": "payload"}, suggested, parameter="query.q")
    assert set(_queries(operation, max_examples=20)) == {"payload"}


@pytest.mark.parametrize(
    "suggested",
    [{"type": "boolean"}, {"type": "object", "required": ["id"], "properties": {"id": {"const": 1}}}],
    ids=["boolean", "object"],
)
def test_suggested_schema_value_that_is_no_text_or_number_is_not_sent(ctx, suggested):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, suggested, parameter="query.q")
    cases = generate_many(operation.as_strategy(), 20)
    assert not any(case._meta.dictionary_draws for case in cases)
    assert all(isinstance(case.query.get("q"), (str, type(None))) for case in cases)


def test_suggested_schemas_fill_body_fields(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items", _path_with_body(_name_body(additionalProperties=False))["/items"]["post"]
    )
    always_suggest(operation, _ONE_VOUCHER, parameter="body.name")
    assert [case.body for case in generate_many(operation.as_strategy(), 5)] == [{"name": "VC-7"}] * 5


def test_suggested_schemas_are_narrowed_to_the_declared_body_field(ctx):
    body = {"type": "object", "properties": {"name": {"type": "string", "maxLength": 5}}, "required": ["name"]}
    operation = ctx.openapi.load_operation("POST /items", _path_with_body(body)["/items"]["post"])
    always_suggest(operation, _ANY_VOUCHER, parameter="body.name")
    assert all(re.fullmatch("VC-[0-9]{1,2}", case.body["name"]) for case in generate_many(operation.as_strategy(), 20))


def test_suggested_schema_value_that_breaks_a_body_field_is_not_sent_as_valid(ctx):
    body = {"type": "object", "properties": {"name": {"type": "string", "maxLength": 3}}, "required": ["name"]}
    operation = ctx.openapi.load_operation("POST /items", _path_with_body(body)["/items"]["post"])
    always_suggest(operation, _VOUCHER, parameter="body.name")
    assert not any(case.body["name"].startswith("VC-") for case in generate_many(operation.as_strategy(), 20))


@pytest.mark.parametrize("schema", [{"type": "nope"}, "payload"], ids=["invalid-schema", "plain-value"])
def test_suggest_rejects_what_is_not_a_schema(ctx, schema):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    with pytest.raises(ValueError, match="Invalid schema"):
        HookContext(operation=operation).suggest(schema, parameter="query.q")


@pytest.mark.parametrize(
    ("suggested", "expected"),
    [
        ({"enum": ["open", "closed"]}, {"open", "closed"}),
        ({"type": "string", "minLength": 4, "maxLength": 4, "enum": ["open", "closed"]}, {"open"}),
        ({"enum": ["open", True, None, {"a": 1}]}, {"open"}),
    ],
    ids=["enum", "narrowed-to-one", "members-that-are-no-text-or-number"],
)
def test_each_member_of_a_fixed_set_is_its_own_suggestion(ctx, suggested, expected):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, suggested, parameter="query.q")
    cases = generate_many(operation.as_strategy(), 30)
    draws = {draw for case in cases for draw in case._meta.dictionary_draws}
    assert {draw.value for draw in draws} == expected and len({draw.entry_index for draw in draws}) == len(expected)


def test_schemas_suggested_through_a_hook_context_become_entries(ctx):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    HookContext(operation=operation).suggest({"const": "payload"}, {"enum": ["a", "b"]}, _VOUCHER, parameter="query.q")
    entries = operation.schema.suggestions.dictionaries["hooks:GET /items:query.q"].entries
    assert [entry.value for entry in entries] == [
        "payload",
        "a",
        "b",
        EntrySchema('{"pattern":"^VC-[0-9]{4}$","type":"string"}'),
    ]


def test_suggest_needs_a_loaded_schema():
    with pytest.raises(RuntimeError, match="`suggest` needs a loaded schema"):
        HookContext().suggest({"const": "payload"}, parameter="query.q")


@pytest.mark.parametrize(
    ("parameter", "message"),
    [
        ("body.", "Body binding key has empty path: `body.`"),
        ("body..name", "Empty segment in path: `body..name`"),
        ("body.na]me", "Invalid segment `na]me` in path: `body.na]me`"),
        ("form.name", "Parameter `form.name` uses unknown location prefix `form`"),
    ],
    ids=["empty-body-path", "empty-segment", "invalid-segment", "unknown-location"],
)
def test_suggest_rejects_invalid_parameter(ctx, parameter, message):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    with pytest.raises(ValueError, match=re.escape(message)):
        HookContext(operation=operation).suggest({"const": "payload"}, parameter=parameter)


@pytest.mark.parametrize(("schema_type", "value"), [("integer", 42), ("number", 42), ("number", 1.5)])
def test_suggested_numbers_fill_parameters_of_their_type(ctx, schema_type, value):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "q", {"type": schema_type})],
        },
    )
    always_suggest(operation, {"const": value}, parameter="query.q")
    assert _queries(operation, 5) == [value] * 5


def test_oldest_suggested_values_are_dropped(ctx):
    operation = ctx.openapi.load_operation("GET /items", _PATHS_ONE_STRING["/items"]["get"])
    always_suggest(operation, {"enum": [f"old-{index}" for index in range(1000)]}, parameter="query.q")
    always_suggest(operation, {"enum": [f"new-{index}" for index in range(1000)]}, parameter="query.q")
    assert all(value.startswith("new-") for value in _queries(operation, 30) if value is not None)


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("probability", [0.05, 0.3, 0.8])
def test_dictionary_substitutes_at_its_configured_rate(ctx, probability):
    schema = _load_schema_with_dictionaries(
        ctx,
        {
            "dictionaries": {"tokens": {"values": ["SENTINEL"]}},
            "generation": {"dictionaries": {"string": {"dictionary": "tokens", "probability": probability}}},
        },
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    substituted = []

    # A rate check needs enough draws that sampling noise stays well inside the tolerance.
    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=1000, phases=[Phase.generate], seed=1)
    def collect(case):
        substituted.append(case.query["q"] == "SENTINEL")

    assert probability - 0.04 < sum(substituted) / len(substituted) < probability + 0.04
