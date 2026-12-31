import json
import re
import sys
from base64 import b64decode
from collections import Counter
from fractions import Fraction
from statistics import median

import jsonschema_rs
import pytest
from hypothesis import HealthCheck, Phase, assume, find, given, settings
from hypothesis import strategies as st
from hypothesis.errors import FailedHealthCheck, InvalidArgument, NoSuchExample, Unsatisfiable
from hypothesis.internal.observability import with_observability_callback
from hypothesis.statistics import collector
from jsonschema_rs import canonical

from schemathesis.config import GenerationConfig
from schemathesis.core.errors import (
    InvalidRegexPattern,
    InvalidSchema,
    RejectedSchemaDefinition,
    UnsupportedRegexPattern,
)
from schemathesis.core.jsonschema import FANCY_REGEX_OPTIONS
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation.hypothesis import examples, setup
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.jsonschema import strategy
from schemathesis.generation.jsonschema.context import Alphabet
from schemathesis.specs.openapi._hypothesis import (
    _canonical_strategy,
    make_positive_strategy,
)
from schemathesis.transport.serialization import Binary
from test.utils import find_first, run_given


def test_end_anchor_after_pattern_normalization():
    compiled = strategy._compiled_pattern(r"^\p{Greek}+$")
    assert compiled is not None
    assert compiled.search("α")
    assert not compiled.search("α\n")


def test_properties_no_value_satisfies_never_discard_draws():
    # A discarded draw ends a whole stateful scenario; `readOnly` request body fields arrive here as `false`.
    schema = {
        "type": "object",
        "required": ["name"],
        "properties": {"name": {"const": "a"}, "id": False, "url": False, "created": False},
        "additionalProperties": False,
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    statuses = []

    with with_observability_callback(
        lambda observation: statuses.append(observation.status) if observation.type == "test_case" else None
    ):

        @run_given(built, max_examples=100, derandomize=True, phases=[Phase.generate])
        def test(value):
            pass

    assert set(statuses) == {"passed"}


CANONICAL_NUMBER_SCHEMAS = [
    {"type": "number", "minimum": 1, "maximum": 5},
    {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
    {"type": "number", "minimum": 1.5, "exclusiveMaximum": 2.5},
    {"type": "number", "maximum": 0},
    {"type": "number", "multipleOf": 0.5},
    {"type": "number", "multipleOf": 0.1, "minimum": -1, "maximum": 1},
    {"type": "number", "multipleOf": 1e-20, "minimum": 1.1, "maximum": 1.1000000000000003},
    {"type": "number", "multipleOf": 1.5, "exclusiveMinimum": 0},
    {"type": "number", "multipleOf": 0.5, "exclusiveMinimum": 1, "exclusiveMaximum": 2.5},
    {"type": "number", "allOf": [{"multipleOf": 0.25}, {"multipleOf": 0.75}]},
    {"type": "number", "minimum": -1e308, "maximum": 1e308},
    {"type": "number", "exclusiveMinimum": 0, "maximum": 1e-320},
    # Bounds outside the float range: only the representable part can be drawn.
    {"type": "number", "minimum": -(10**400), "maximum": 10**400},
    # No float passes the minimum, leaving the integers above it.
    {"type": "number", "minimum": 10**400},
    # A fractional grid reaches past the float range.
    {"type": "number", "multipleOf": 0.3, "minimum": 10**308},
    # The nearest float to the bound sits above it, yet counts as the bound once compared as a float.
    {"type": "number", "exclusiveMinimum": 10**25, "maximum": 1e308},
    {"type": "number", "minimum": -1e308, "exclusiveMaximum": -(10**25)},
    # No float lies at or below the maximum.
    {"type": "number", "maximum": -(10**400)},
    # Grid points round to a float that one of the two readings puts outside the bounds.
    {"type": "number", "multipleOf": 0.1, "minimum": 10**18 - 1000, "maximum": 10**18 - 1},
]


CANONICAL_INTEGER_SCHEMAS = [
    {"type": "integer", "minimum": 1, "maximum": 10},
    {"type": "integer", "multipleOf": 7, "minimum": 0, "maximum": 10**6},
    # Two `multipleOf` values the canonicalizer cannot merge into one.
    {"type": "number", "allOf": [{"multipleOf": 1e308}, {"multipleOf": 3e307}]},
]


CANONICAL_OBJECT_SCHEMAS = [
    {"type": "object"},
    {"type": "object", "properties": {"a": {"type": "integer"}}},
    {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "required": ["a"]},
    {"type": "object", "properties": {"a": {"type": "string", "minLength": 2}}},
    {"type": "object", "properties": {"a": {"type": "object", "properties": {"b": {"type": "integer"}}}}},
    {"type": "object", "required": ["a"]},
    {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a", "b"]},
    {"type": "object", "properties": {"a": {"anyOf": [{"type": "integer"}, {"type": "string"}]}}},
    {
        "allOf": [
            {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]},
            {"type": "object", "properties": {"a": {"minimum": 5}, "b": {"type": "string"}}},
        ]
    },
    {"type": "object", "additionalProperties": {"type": "integer"}},
    # The required key's value must be valid against `additionalProperties`.
    {"type": "object", "required": ["a"], "additionalProperties": {"type": "string", "minLength": 2}},
    {
        "type": "object",
        "properties": {"a": {"type": "integer"}},
        "required": ["a"],
        "additionalProperties": {"type": "array", "items": {"type": "integer"}},
    },
    {"type": "object", "additionalProperties": {"type": "object", "properties": {"b": {"type": "integer"}}}},
    {"type": "object", "additionalProperties": {"anyOf": [{"type": "integer"}, {"type": "boolean"}]}},
    {"type": "object", "minProperties": 2},
    {"type": "object", "maxProperties": 2},
    {"type": "object", "minProperties": 2, "maxProperties": 2},
    # A `minProperties` beyond the extra keys drawn by default.
    {"type": "object", "minProperties": 8},
    {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "minProperties": 1},
    {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"], "maxProperties": 1},
    {
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "string"}},
        "additionalProperties": False,
        "minProperties": 2,
    },
    {"type": "object", "propertyNames": {"enum": ["a", "b", "c"]}, "minProperties": 2},
    {"type": "object", "propertyNames": {"maxLength": 3}},
    {"type": "object", "propertyNames": {"pattern": "^x"}, "maxProperties": 3},
    {"type": "object", "propertyNames": {"pattern": "x[0-9]+"}, "minProperties": 2},
    {"type": "object", "propertyNames": {"maxLength": 4, "pattern": "^x"}, "minProperties": 2},
    {"type": "object", "propertyNames": {"anyOf": [{"pattern": "x[0-9]+"}, {"maxLength": 3}]}},
    {"type": "object", "patternProperties": {"^a": {"type": "integer"}}, "required": ["ax"]},
    {"type": "object", "properties": {"ab": {"minimum": 1}}, "patternProperties": {"^a": {"type": "integer"}}},
    {
        "type": "object",
        "patternProperties": {"^a": {"type": "integer"}},
        "additionalProperties": False,
        "minProperties": 2,
    },
    {"type": "object", "patternProperties": {"^a": {"type": "integer"}}, "propertyNames": {"enum": ["a1", "zz"]}},
    # Python reads `\d` as any Unicode digit, the validator as ASCII only.
    {"type": "object", "patternProperties": {"^\\d": {"type": "integer"}}},
]


CANONICAL_ARRAY_SCHEMAS = [
    {"type": "array", "items": {"type": "integer"}},
    {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 4},
    {"type": "array", "items": {"type": "integer"}, "uniqueItems": True, "minItems": 3},
    {"type": "array", "items": {"type": "number"}, "uniqueItems": True, "minItems": 2},
    # No float passes the minimum, and the integers above it never run out.
    {"type": "array", "items": {"type": "number", "minimum": 10**400}, "uniqueItems": True, "minItems": 2},
    {"type": "array", "items": True, "uniqueItems": True, "minItems": 2, "maxItems": 5},
    {"type": "array", "items": {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}},
    {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}, "maxItems": 3},
    {"type": "object", "properties": {"xs": {"type": "array", "items": {"type": "integer"}}}, "required": ["xs"]},
    {"type": "array", "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]}},
    {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 3},
    {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}]},
    {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "items": False},
    {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "maxItems": 1},
    {"type": "array", "prefixItems": [{"type": "integer"}], "items": {"type": "string"}, "minItems": 3},
    {"type": "array", "prefixItems": [{"type": "integer"}], "items": {"type": "string"}, "maxItems": 4},
    {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "integer"}], "uniqueItems": True, "minItems": 4},
    {"type": "array", "prefixItems": [{"type": "object", "required": ["a"]}], "items": {"type": "array"}},
    {"type": "array", "contains": {"type": "integer"}},
    {"type": "array", "items": {"type": "number"}, "contains": {"type": "integer"}},
    {"type": "array", "items": {"type": "string"}, "contains": {"const": "A"}},
    {"type": "array", "contains": {"type": "integer"}, "minItems": 3},
    {"type": "array", "contains": {"type": "integer"}, "maxItems": 1},
    {"type": "array", "contains": {"const": "A"}, "minContains": 2},
    {"type": "array", "items": {"type": "integer"}, "contains": {"minimum": 10}, "minContains": 3, "minItems": 5},
    {"type": "array", "prefixItems": [{"type": "string"}], "contains": {"type": "integer"}},
    {"type": "array", "contains": {"type": "integer"}, "maxContains": 2},
    {
        "type": "array",
        "items": {"type": "integer"},
        "contains": {"minimum": 10},
        "minContains": 2,
        "maxContains": 3,
        "minItems": 5,
    },
    {"type": "array", "items": {"type": "integer"}, "contains": {"type": "integer"}, "maxContains": 3, "minItems": 3},
    {
        "type": "array",
        "items": {"type": "string"},
        "contains": {"type": "string", "minLength": 5},
        "uniqueItems": True,
        "minItems": 3,
    },
    # Matches and filler come from disjoint schemas, so uniqueness holds across the join.
    {"type": "array", "contains": {"type": "integer"}, "maxContains": 2, "uniqueItems": True},
    # No appended element can match `contains`, so a prefix position takes the match.
    {
        "type": "array",
        "prefixItems": [{"type": "integer"}],
        "items": {"type": "string"},
        "contains": {"type": "integer", "minimum": 10},
    },
    # A prefix position that may match by chance is kept away from a `contains` with `maxContains`.
    {"type": "array", "prefixItems": [{"type": "integer"}], "contains": {"minimum": 10}, "maxContains": 1},
    # Where it cannot be kept away, the count is checked against the schema instead.
    {"type": "array", "prefixItems": [{"type": "string"}], "contains": {"type": "integer"}, "maxContains": 1},
    # Every element matches, so `contains` takes the room that `maxContains` and the length bound leave.
    {"type": "array", "items": {"type": "integer"}, "contains": {"type": "integer"}, "maxContains": 3, "maxItems": 5},
    # `maxContains` keeps two `contains` apart that would otherwise merge into one element.
    {
        "type": "array",
        "uniqueItems": True,
        "allOf": [{"contains": {"const": "A"}, "maxContains": 2}, {"contains": {"const": "B"}}],
    },
    # Distinct values run out before `maxContains` does, so `contains` takes no extra room.
    {
        "type": "array",
        "items": {"enum": [1, 2]},
        "contains": {"enum": [1, 2]},
        "maxContains": 2,
        "uniqueItems": True,
        "minItems": 2,
    },
    # The intersection stays an unmerged `allOf`, so `contains` becomes a filter.
    {
        "type": "array",
        "items": {"type": "string"},
        "contains": {"$ref": "#/$defs/long"},
        "$defs": {"long": {"minLength": 4}},
    },
    # Same for the filler that `maxContains` needs.
    {
        "type": "array",
        "items": {"type": "string"},
        "contains": {"$ref": "#/$defs/long"},
        "maxContains": 1,
        "$defs": {"long": {"minLength": 4}},
    },
    # A `contains` matched by the truncated prefix must not append past where it stops.
    {
        "type": "array",
        "prefixItems": [{"enum": [1, 2]}, {"enum": [1, 2]}, {"enum": [1, 2]}],
        "contains": {"type": "integer"},
        "uniqueItems": True,
    },
    # The same where `maxContains` would otherwise leave room to append into.
    {
        "type": "array",
        "prefixItems": [{"enum": [1, 2]}, {"enum": [1, 2]}, {"enum": [1, 2]}],
        "contains": {"minimum": 10},
        "minContains": 0,
        "maxContains": 1,
        "uniqueItems": True,
    },
    # A later position matches `contains`, so an earlier one avoids its few distinct values.
    {"prefixItems": [{}, {"type": "null"}], "items": False, "uniqueItems": True, "contains": {"const": None}},
    {
        "prefixItems": [{}, {}, {"const": 1}],
        "items": False,
        "uniqueItems": True,
        "contains": {"enum": [1, 2]},
        "minContains": 2,
    },
    # No schema expresses what the position and `contains` accept together, so the position is not narrowed to it.
    {
        "type": "array",
        "prefixItems": [{"patternProperties": {"^a": {"type": "null"}}}],
        "contains": {"properties": {"a": {}}, "additionalProperties": {"type": "integer"}},
    },
    {
        "type": "array",
        "prefixItems": [{"patternProperties": {"^a": {"type": "null"}}}],
        "contains": {"properties": {"a": {}}, "additionalProperties": {"type": "integer"}},
        "maxContains": 1,
    },
    {
        "type": "array",
        "items": {"patternProperties": {"^a": {"type": "null"}}},
        "contains": {"additionalProperties": {"const": None}, "patternProperties": {"^[bc]$": {"type": "null"}}},
        "minContains": 0,
        "maxContains": 0,
    },
    # Nor values `items` accepts that `contains` rejects.
    {
        "type": "array",
        "items": {"additionalProperties": {"const": None}, "patternProperties": {"^[bc]$": {"type": "null"}}},
        "contains": {"not": {"patternProperties": {"^a": {"type": "null"}}}},
        "minContains": 0,
        "maxContains": 1,
    },
    # Nor can it tell whether two positions share a value, so a repeat is still tried.
    {
        "type": "array",
        "prefixItems": [
            {"patternProperties": {"^a": {"type": "null"}}},
            {"properties": {"a": {}}, "additionalProperties": {"type": "integer"}},
        ],
        "maxItems": 2,
        "not": {"uniqueItems": True},
    },
]


# Formats the validator asserts, so drawn values can be checked against the schema.
ASSERTED_FORMATS = [
    "date",
    "date-time",
    "time",
    "duration",
    "email",
    "idn-email",
    "hostname",
    "idn-hostname",
    "ipv4",
    "ipv6",
    "uri",
    "uri-reference",
    "uri-template",
    "iri",
    "iri-reference",
    "json-pointer",
    "relative-json-pointer",
    "uuid",
]


# Each row pairs a schema with predicates some drawn value must satisfy; `()` only checks validity.
CANONICAL_CASES = [
    *[(schema, ()) for schema in CANONICAL_NUMBER_SCHEMAS],
    *[(schema, ()) for schema in CANONICAL_INTEGER_SCHEMAS],
    *[(schema, ()) for schema in CANONICAL_OBJECT_SCHEMAS],
    *[(schema, ()) for schema in CANONICAL_ARRAY_SCHEMAS],
    *[({"type": "string", "format": name}, ()) for name in ASSERTED_FORMATS],
    # An unknown format is an annotation: it must neither block generation nor narrow the strings.
    ({"type": "string", "format": "decimal", "minLength": 3, "maxLength": 6}, ()),
    ({"type": "string", "format": "uuid", "minLength": 36, "maxLength": 36}, ()),
    ({"type": "string", "format": "hostname", "pattern": "^a"}, ()),
    # A pattern is a search, so the value may contain anything around the match.
    ({"type": "string", "pattern": "^x"}, (lambda value: len(value) > 1,)),
    # Python's `re` matches `$` before a trailing newline; the validator does not.
    ({"type": "string", "pattern": "x$"}, ()),
    ({"type": "string", "pattern": "[0-9]{2}", "maxLength": 4}, ()),
    (
        {"type": "string", "pattern": r"^(\+\d{1,3})?\d*", "minLength": 1, "maxLength": 10},
        (str.isdigit, lambda value: value.startswith("+")),
    ),
    # Python reads the shorthand classes over the whole of Unicode, the validator over ASCII only.
    ({"type": "string", "pattern": "^\\d+"}, (lambda value: len(value) > 1,)),
    ({"type": "string", "pattern": "^[\\w]+"}, ()),
    ({"type": "string", "pattern": "\\s"}, ()),
    # A value and a format inside `not` each rule out strings the rest of the schema still accepts.
    ({"allOf": [{"type": "string", "pattern": "^[ab]$"}, {"not": {"const": "a"}}]}, (lambda value: value == "b",)),
    ({"allOf": [{"type": "string", "maxLength": 3}, {"not": {"format": "regex"}}]}, ()),
    # A format and a pattern inside `not` at once: each run has to keep filtering on its own.
    (
        {"allOf": [{"type": "string"}, {"not": {"format": "ipv4"}}, {"not": {"pattern": "^z"}}]},
        # Any lowercase first letter the pattern leaves allowed; one fixed letter is too rare a draw.
        (lambda value: "a" <= value[:1] <= "y",),
    ),
    # Each violation needs its own key; the base draw's bounds leave room for both while still reaching `minProperties`.
    (
        {
            "type": "object",
            "minProperties": 3,
            "maxProperties": 4,
            "allOf": [
                {"not": {"additionalProperties": {"type": "string"}}},
                {"not": {"propertyNames": {"pattern": "^a"}}},
            ],
        },
        (),
    ),
    # `not` over a reference: the negation is whatever the target rejects, wherever it is.
    (
        {"not": {"$ref": "#/$defs/text"}, "$defs": {"text": {"type": "string"}}},
        (lambda value: isinstance(value, list),),
    ),
    (
        {"not": {"$ref": "#/$defs/tagged"}, "$defs": {"tagged": {"type": "object", "required": ["x"]}}},
        (lambda value: isinstance(value, dict) and "x" not in value,),
    ),
    (
        {
            "type": "object",
            "properties": {"a": {"not": {"$ref": "#/$defs/text"}}},
            "required": ["a"],
            "$defs": {"text": {"type": "string"}},
        },
        (lambda value: isinstance(value["a"], dict),),
    ),
    (
        {
            "type": "array",
            "items": {"not": {"$ref": "#/$defs/text"}},
            "minItems": 1,
            "$defs": {"text": {"type": "string"}},
        },
        (lambda value: isinstance(value[0], list),),
    ),
    (
        {
            "allOf": [{"type": "object"}, {"not": {"$ref": "#/$defs/tagged"}}],
            "$defs": {"tagged": {"type": "object", "required": ["x"]}},
        },
        (lambda value: len(value) > 0,),
    ),
    # `not` over a target that refers further: the negation includes the definitions it refers to.
    (
        {
            "not": {"$ref": "#/$defs/outer"},
            "$defs": {
                "outer": {
                    "type": "object",
                    "properties": {"inner": {"$ref": "#/$defs/inner"}},
                    "required": ["inner"],
                },
                "inner": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
            },
        },
        (lambda value: isinstance(value, dict) and isinstance(value.get("inner"), dict),),
    ),
    (
        {
            "not": {"$ref": "#/$defs/a"},
            "$defs": {
                "a": {"type": "object", "properties": {"b": {"$ref": "#/$defs/b"}}, "required": ["b"]},
                "b": {"type": "object", "properties": {"c": {"$ref": "#/$defs/c"}}, "required": ["c"]},
                "c": {"type": "object", "properties": {"d": {"type": "integer"}}, "required": ["d"]},
            },
        },
        (lambda value: isinstance(value, dict) and isinstance(value.get("b"), dict),),
    ),
    # `not` over `uniqueItems` requires a repeat, which no drawn array may be missing.
    (
        {"not": {"type": "array", "uniqueItems": True}},
        (lambda value: isinstance(value, list) and len(value) > 2,),
    ),
    (
        {"not": {"type": "array", "uniqueItems": True, "minItems": 2}},
        (lambda value: isinstance(value, list),),
    ),
    # A key that keeps an element from matching `contains` must still be valid against the schema for that position.
    (
        {
            "type": "array",
            "contains": {"type": "object", "properties": {"a": {}}, "propertyNames": {"enum": ["a", "zz"]}},
            "minContains": 0,
            "maxContains": 1,
            "unevaluatedItems": {
                "type": "object",
                "properties": {"a": {}, "b": {}},
                "additionalProperties": False,
            },
        },
        (lambda value: len(value) > 0,),
    ),
    (
        {
            "type": "array",
            "contains": {"type": "object", "additionalProperties": {"type": "string"}},
            "maxContains": 1,
            "unevaluatedItems": {
                "type": "object",
                "propertyNames": {"enum": ["a", "zz"]},
                "maxProperties": 1,
            },
        },
        (lambda value: len(value) > 0,),
    ),
    # An undeclared key that makes the value fail the `not` subschema must still match `additionalProperties`.
    (
        {
            "not": {
                "type": "object",
                "propertyNames": {"enum": ["a", "zz"]},
                "additionalProperties": {"type": "string"},
            },
            "additionalProperties": {"type": "integer"},
        },
        (lambda value: isinstance(value, dict) and len(value) > 0,),
    ),
    # A `$ref` refers to the schema to draw from, and repeats of it draw the same way.
    ({"$ref": "#/$defs/text", "$defs": {"text": {"type": "string", "minLength": 3}}}, ()),
    (
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/text"}, "b": {"$ref": "#/$defs/text"}},
            "required": ["a", "b"],
            "$defs": {"text": {"type": "string", "minLength": 3}},
        },
        (),
    ),
    ({"type": "array", "items": {"$ref": "#/$defs/n"}, "$defs": {"n": {"type": "integer"}}}, ()),
    ({"$ref": "#/$defs/a", "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"type": "integer"}}}, ()),
    # A schema that refers to itself: shallow instances are instances, and deeper ones stay reachable.
    (
        {
            "$ref": "#/$defs/node",
            "$defs": {
                "node": {
                    "type": "object",
                    "properties": {"child": {"$ref": "#/$defs/node"}, "value": {"type": "integer"}},
                    "required": ["value"],
                }
            },
        },
        (lambda value: isinstance(value.get("child"), dict),),
    ),
    (
        {
            "$ref": "#/$defs/a",
            "$defs": {
                "a": {"type": "object", "properties": {"b": {"$ref": "#/$defs/b"}}},
                "b": {"type": "object", "properties": {"a": {"$ref": "#/$defs/a"}}},
            },
        },
        (),
    ),
    ({}, ()),
    ({"type": "object", "properties": {"a": False}}, (lambda value: "a" not in value,)),
    # A key the pattern matches is drawable even though no property declares it.
    (
        {"type": "object", "patternProperties": {"^a": {"type": "integer"}}},
        (lambda value: any(key.startswith("a") for key in value),),
    ),
    # Each pattern matches keys of its own; one matched by both is only reachable by chance.
    (
        {"type": "object", "patternProperties": {"^a": {"type": "integer"}, "b$": {"multipleOf": 2}}},
        (
            lambda value: any(key.startswith("a") for key in value),
            lambda value: any(key.endswith("b") for key in value),
        ),
    ),
    # A pattern Python `re` rejects matches no keys, but the rest of the schema still generates.
    ({"type": "object", "patternProperties": {r"\p{L}": {"type": "integer"}}}, ()),
    # A key both patterns match must be valid against both schemas.
    (
        {
            "type": "object",
            "patternProperties": {"^a": {"type": "integer"}, "^ab": {"multipleOf": 2}},
            "additionalProperties": False,
            "minProperties": 1,
        },
        (lambda value: any(key.startswith("ab") for key in value),),
    ),
    (
        {"type": "object", "patternProperties": {"^a": {"type": "integer"}}, "additionalProperties": False},
        (lambda value: len(value) > 1,),
    ),
    # `maxProperties` narrows the sizes, it does not pin the object to its minimum size.
    (
        {"type": "object", "properties": {"a": {"type": "integer"}}, "maxProperties": 3},
        (lambda value: len(value) == 3,),
    ),
    # A `minProperties` past the extras drawn by default does not pin the object either.
    ({"type": "object", "minProperties": 6}, (lambda value: len(value) > 6,)),
    ({"type": "object", "minProperties": 6, "maxProperties": 8}, (lambda value: len(value) == 8,)),
    (
        {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]},
        (lambda value: set(value) - {"a"},),
    ),
    (
        {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": {"type": "string"}},
        (lambda value: set(value) - {"a"},),
    ),
    (
        {"type": "array", "prefixItems": [{"type": "integer"}], "items": {"type": "string"}},
        (lambda value: len(value) > 1,),
    ),
    # Arrays shorter than the prefix are instances whenever `minItems` allows them.
    (
        {"type": "array", "prefixItems": [{"const": 1}, {"const": 2}]},
        (lambda value: len(value) == 0, lambda value: len(value) == 1),
    ),
    (
        {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "minItems": 1, "maxItems": 4},
        (lambda value: len(value) == 1,),
    ),
    # A cycle in a prefix position accepts no value there; the shorter arrays are the instances.
    (
        {"type": "array", "prefixItems": [{"$ref": "#"}, {"type": "integer"}], "maxItems": 3},
        (lambda value: len(value) == 0,),
    ),
    # `#` refers to the document itself; canonicalization resolves these cycles before generation sees them.
    ({"type": "object", "properties": {"child": {"$ref": "#"}}}, ()),
    ({"type": "object", "properties": {"kids": {"type": "array", "items": {"$ref": "#"}}}}, ()),
    ({"contains": {"$ref": "#"}}, (lambda value: isinstance(value, list) and len(value) > 0,)),
    ({"contains": {"required": ["a"], "$ref": "#"}}, (lambda value: isinstance(value, list) and len(value) > 0,)),
    (
        {"items": {"required": ["a"], "$ref": "#"}, "maxItems": 2},
        (lambda value: isinstance(value, list) and len(value) > 0,),
    ),
    # An array longer than the `contains` element, not only the shortest one that matches it.
    ({"type": "array", "items": {"type": "integer"}, "contains": {"const": 1}}, (lambda value: len(value) > 1,)),
    # Two `contains` the canonical form keeps side by side; both values appear.
    (
        {
            "type": "array",
            "items": {"type": "string"},
            "allOf": [{"contains": {"const": "A"}}, {"contains": {"const": "B"}}],
        },
        (lambda value: "A" in value and "B" in value,),
    ),
    # `contains` subschemas pinned to distinct values can share a unique array.
    (
        {
            "type": "array",
            "items": {"type": "string"},
            "uniqueItems": True,
            "allOf": [{"contains": {"const": "A"}}, {"contains": {"const": "B"}}],
        },
        (lambda value: "A" in value and "B" in value,),
    ),
    # Every item matches `contains`, so `maxContains`, not the filler, provides the lower size bound.
    (
        {
            "type": "array",
            "items": {"type": "string", "pattern": "^a{5,}$"},
            "contains": {"minLength": 3},
            "maxContains": 5,
            "minItems": 3,
        },
        (lambda value: len(value) > 3,),
    ),
    # Only the prefix can match `contains`, so that position takes the match, and the tail still grows.
    (
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}],
            "items": {"type": "string"},
            "contains": {"type": "integer"},
        },
        (lambda value: len(value) > 1,),
    ),
    # Both `contains` match the same value, so one element covers them in a unique array.
    (
        {
            "type": "array",
            "items": {"type": "string"},
            "allOf": [{"contains": {"const": "A"}}, {"contains": {"pattern": "^A$"}}],
            "uniqueItems": True,
        },
        (lambda value: value == ["A"], lambda value: len(value) > 1),
    ),
    # The prefix position always matches, so it is the one match `maxContains` allows.
    (
        {"type": "array", "prefixItems": [{"type": "integer"}], "contains": {"type": "integer"}, "maxContains": 1},
        (lambda value: len(value) > 1,),
    ),
    # Several distinct matches, drawn apart from the filler they cannot equal.
    (
        {
            "type": "array",
            "items": {"type": "integer"},
            "contains": {"minimum": 10},
            "minContains": 3,
            "maxContains": 4,
            "uniqueItems": True,
            "minItems": 5,
        },
        (lambda value: sum(item >= 10 for item in value) == 3 and any(item < 10 for item in value),),
    ),
    # `maxContains` of zero: every position has to avoid matching `contains`.
    (
        {"type": "array", "contains": {"type": "integer"}, "minContains": 0, "maxContains": 0, "minItems": 2},
        (lambda value: len(value) > 2,),
    ),
    # Three positions cannot all differ over two values, so the array stops at two, in either order.
    (
        {"type": "array", "prefixItems": [{"enum": [1, 2]}, {"enum": [1, 2]}, {"enum": [1, 2]}], "uniqueItems": True},
        (lambda value: value == [1, 2], lambda value: value == [2, 1]),
    ),
    # A `contains` that adds no element builds nothing, yet the array still grows past the empty one.
    (
        {
            "type": "array",
            "contains": {"type": "object", "patternProperties": {"^a": {"type": "integer"}}},
            "minContains": 0,
            "maxContains": 2,
        },
        (lambda value: len(value) > 0,),
    ),
    # `maxItems` leaves `items` applying to no position.
    (
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}],
            "items": {"$ref": "#/$defs/unbuildable"},
            "maxItems": 1,
            "$defs": {"unbuildable": {"type": "object", "minProperties": 2}},
        },
        (lambda value: len(value) == 1,),
    ),
    # A position may take the `contains` match, so the shortest array is reachable, and so is a longer one.
    (
        {"type": "array", "prefixItems": [{"type": "integer"}], "contains": {"const": 7}, "maxItems": 2},
        (lambda value: value == [7], lambda value: len(value) == 2),
    ),
    # The same where `maxContains` allows only that one match.
    (
        {"type": "array", "prefixItems": [{"type": "string"}], "contains": {"minLength": 4}, "maxContains": 1},
        (lambda value: len(value) == 1, lambda value: len(value) > 1),
    ),
    # A `contains` the prefix already matches needs no distinct value of its own.
    (
        {
            "type": "array",
            "prefixItems": [{"enum": [1, 2]}, {"enum": [1, 2]}, {"enum": [1, 2]}],
            "contains": {"enum": [1, 2]},
            "uniqueItems": True,
        },
        (lambda value: len(value) == 2,),
    ),
    # A `contains` the prefix matches adds no appendable element; the next `contains` takes over `minItems`.
    (
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}],
            "items": {"type": "string"},
            "allOf": [{"contains": {"type": "integer"}}, {"contains": {"type": "string"}, "maxContains": 3}],
            "minItems": 4,
        },
        (lambda value: len(value) == 4,),
    ),
    # A pinned position closes the tail, and the shorter arrays are still instances.
    (
        {"type": "array", "prefixItems": [{"type": "integer"}], "items": False},
        (lambda value: len(value) == 0, lambda value: len(value) == 1),
    ),
    # Both prefix positions always match the `contains` with `maxContains`, so only shorter arrays remain.
    (
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}, {"type": "integer"}],
            "contains": {"type": "integer"},
            "maxContains": 1,
        },
        (lambda value: len(value) == 1,),
    ),
    # The tail runs out of distinct values below `minItems`, so the `contains` element fills the rest.
    (
        {
            "type": "array",
            "items": {"enum": [1, 2, 3]},
            "contains": {"const": 2},
            "minContains": 0,
            "maxContains": 1,
            "minItems": 3,
            "uniqueItems": True,
        },
        (lambda value: len(value) == 3,),
    ),
    # The wider `contains` comes first and is merged into the stricter one with `maxContains` after it.
    (
        {
            "type": "array",
            "items": {"enum": ["A", "X"]},
            "uniqueItems": True,
            "allOf": [{"contains": {"enum": ["A", "B"]}}, {"contains": {"const": "A"}, "maxContains": 2}],
        },
        (lambda value: value == ["A"],),
    ),
    (
        {
            "type": "array",
            "items": {"type": "string"},
            "uniqueItems": True,
            "allOf": [{"contains": {"minLength": 1}}, {"contains": {"minLength": 2}, "maxContains": 2}],
        },
        (lambda value: len(value) == 1 and len(value[0]) >= 2,),
    ),
    # A prefix too wide to match cheaply skips the distinct-value check and still draws in full.
    (
        {
            "type": "array",
            "uniqueItems": True,
            "minItems": 17,
            "prefixItems": [{"enum": [index, index + 100]} for index in range(17)],
        },
        (lambda value: len(value) == 17,),
    ),
    # A `contains` inside another `contains`'s values cannot be avoided; the final array has to be counted.
    (
        {
            "type": "array",
            "items": {"enum": ["A", "B"]},
            "allOf": [{"contains": {"enum": ["A", "B"]}, "maxContains": 3}, {"contains": {"const": "A"}}],
        },
        (lambda value: len(value) > 1,),
    ),
    # One element matches both `contains` at once, so they do not need a distinct value each.
    (
        {
            "type": "array",
            "uniqueItems": True,
            "items": {"enum": ["A", "X"]},
            "allOf": [{"contains": {"const": "A"}, "maxContains": 2}, {"contains": {"enum": ["A", "B"]}}],
        },
        (lambda value: value == ["A"],),
    ),
    # Only one assignment hands every position a distinct value, and it is not the greedy one.
    (
        {
            "type": "array",
            "uniqueItems": True,
            "minItems": 4,
            "prefixItems": [{"enum": [1, 2]}, {"enum": [1, 2]}, {"enum": [3, 4]}, {"enum": [1, 3]}],
        },
        (lambda value: len(value) == 4,),
    ),
    # Extra keys have no value to hold, so the object stays with only its named keys.
    (
        {
            "type": "object",
            "additionalProperties": {
                "type": "array",
                "items": {"type": "integer"},
                "contains": {"type": "integer"},
                "maxContains": 2,
                "minItems": 4,
            },
        },
        (lambda value: value == {},),
    ),
    # `contains`, the elements, and the filler that keeps `maxContains` all overlap through `$defs` pointers.
    (
        {
            "type": "array",
            "items": {"$ref": "#/$defs/text"},
            "contains": {"$ref": "#/$defs/long"},
            "maxContains": 1,
            "minItems": 2,
            "$defs": {"text": {"type": "string"}, "long": {"minLength": 4}},
        },
        (lambda value: any(len(item) >= 4 for item in value) and any(len(item) < 4 for item in value),),
    ),
    (
        {
            "type": "array",
            "items": {"$ref": "#/$defs/text"},
            "contains": {"$ref": "#/definitions/long"},
            "$defs": {"text": {"type": "string"}},
            "definitions": {"long": {"minLength": 4}},
        },
        (lambda value: any(len(item) >= 4 for item in value) and any(len(item) < 4 for item in value),),
    ),
    # Under a pointer target, `maxContains` leaves no filler for the positions under `maxItems`.
    (
        {
            "$ref": "#/$defs/node",
            "$defs": {
                "node": {
                    "type": "array",
                    "items": {"type": "null"},
                    "contains": {"type": "null"},
                    "maxContains": 1,
                    "maxItems": 2,
                }
            },
        },
        (lambda value: value == [None],),
    ),
    # A `contains` with `pattern` cannot be negated constructively, so the filler keeps `maxContains` by filtering.
    (
        {"type": "array", "items": {"type": "string"}, "contains": {"pattern": "^a"}, "maxContains": 1, "minItems": 2},
        (lambda value: len(value) >= 2,),
    ),
    # Within `items` the matches of the two `contains` do not overlap, so merging them would lose both.
    (
        {
            "type": "array",
            "items": {"enum": [1, "aa"]},
            "uniqueItems": True,
            "allOf": [{"contains": {"enum": [1, "bb"]}}, {"contains": {"enum": ["aa", "bb"]}}],
        },
        (lambda value: len(value) == 2,),
    ),
    # The element for one `contains` may not count against another's `maxContains`.
    (
        {
            "type": "array",
            "items": {"type": "string"},
            "allOf": [{"contains": {"const": "A"}, "maxContains": 1}, {"contains": {"minLength": 1}}],
        },
        (lambda value: len(value) > 1,),
    ),
    (
        {
            "type": "array",
            "items": {"enum": ["A", "B"]},
            "allOf": [
                {"contains": {"const": "A"}, "maxContains": 1},
                {"contains": {"enum": ["A", "B"]}, "minContains": 2},
            ],
        },
        (lambda value: len(value) > 2,),
    ),
    # A `contains` with a pattern Python `re` rejects cannot generate values, so it filters the elements.
    (
        {"type": "array", "items": {"type": "string"}, "contains": {"pattern": "\\p{L}"}},
        (lambda value: len(value) > 1,),
    ),
    # The same `contains` under `maxContains`, where the filler also has to provably not match it.
    (
        {
            "type": "array",
            "items": {"type": "string"},
            "contains": {"pattern": "\\p{L}"},
            "maxContains": 1,
            "minItems": 2,
        },
        (lambda value: len(value) == 2,),
    ),
    # Every array that `items` accepts has distinct elements here, so no filler can follow the one match.
    (
        {
            "type": "array",
            "items": {
                "type": "array",
                "prefixItems": [{"type": "null"}, {"type": "boolean"}],
                "unevaluatedItems": False,
            },
            "contains": {"type": "array", "uniqueItems": True},
            "maxContains": 1,
        },
        (),
    ),
    (
        {
            "type": "array",
            "items": {"type": "array", "prefixItems": [{"type": "null"}, {"type": "boolean"}], "items": False},
            "contains": {"type": "array", "uniqueItems": True, "minItems": 1},
            "minContains": 1,
            "maxContains": 2,
        },
        (lambda value: len(value) == 2,),
    ),
    # Fillers are the arrays repeating an element.
    (
        {
            "type": "array",
            "items": {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "integer"}], "items": False},
            "contains": {"type": "array", "uniqueItems": True},
            "maxContains": 1,
        },
        (lambda value: len(value) > 1,),
    ),
    # Prefix positions and `contains` still leave an element to repeat.
    (
        {"type": "array", "prefixItems": [{"type": "integer"}], "not": {"uniqueItems": True}},
        (lambda value: len(value) > 2,),
    ),
    (
        {
            "type": "array",
            "prefixItems": [{"enum": [1, 2]}, {"enum": [2, 3]}],
            "items": False,
            "not": {"uniqueItems": True},
        },
        (lambda value: value == [2, 2],),
    ),
    (
        {
            "type": "array",
            "items": {"type": "integer"},
            "contains": {"const": 1},
            "maxContains": 1,
            "not": {"uniqueItems": True},
        },
        (lambda value: len(value) > 2,),
    ),
    # Which branch applies depends on the value, so both have to be reachable.
    (
        {
            "type": "object",
            "if": {"required": ["a"]},
            "then": {"required": ["b"]},
            "else": {"required": ["c"]},
            "properties": {"a": {"type": "integer"}, "b": {"type": "string"}, "c": {"type": "boolean"}},
        },
        (lambda value: "a" in value, lambda value: "a" not in value),
    ),
    ({"not": {"type": "string"}}, (lambda value: isinstance(value, list),)),
    ({"type": "object", "properties": {"a": {"not": {"enum": [1, 2]}}}, "required": ["a"]}, ()),
    # Two formats on one value: every ipv4 is a hostname, so the pair is satisfiable.
    (
        {"allOf": [{"type": "string", "format": "hostname"}, {"type": "string", "format": "ipv4"}]},
        (lambda value: len(value) > 0,),
    ),
    # Two patterns on one value; the second is unanchored and must still match inside the first match.
    (
        {"type": "string", "allOf": [{"pattern": "^[a-z]+$"}, {"pattern": "a"}]},
        (lambda value: "a" in value and len(value) > 1,),
    ),
    # A pattern Python `re` rejects can still filter, as long as another pattern generates the values.
    (
        {"type": "string", "allOf": [{"pattern": "^[a-zA-Z]{3}$"}, {"pattern": "\\p{L}"}]},
        (lambda value: len(value) == 3,),
    ),
    # The same behind a format generator.
    (
        {"type": "string", "format": "uuid", "pattern": "\\p{L}"},
        (lambda value: any(character.isalpha() for character in value),),
    ),
    (
        {"type": "string", "minLength": 1, "not": {"pattern": "[^a-z]"}},
        (lambda value: len(value) > 3 and len(set(value)) > 1,),
    ),
    (
        {"type": "integer", "minimum": 0, "maximum": 20, "not": {"multipleOf": 3}},
        (lambda value: value % 3 == 1, lambda value: value % 3 == 2, lambda value: value == 20),
    ),
    (
        {"type": "number", "minimum": 0, "maximum": 5, "not": {"multipleOf": 0.5}},
        (lambda value: 0 < value < 0.5, lambda value: value > 4.5),
    ),
    (
        {"type": "number", "minimum": 0, "maximum": 5, "not": {"type": "integer"}},
        (lambda value: 0 < value < 1, lambda value: value > 4),
    ),
    # A quantifier only the project-wide regex options accept; the key grammar has to survive it.
    (
        {"type": "object", "patternProperties": {r"\w{1,100000}": {"type": "string"}}},
        (lambda value: len(value) > 0,),
    ),
    ({"type": "string", "pattern": r"[\p{L}\p{N}]+"}, (lambda value: len(value) > 1,)),
    ({"type": "string", "pattern": r"[\p{L}\p{M}\p{S}\p{N}\p{P}]+"}, (lambda value: len(value) > 1,)),
    # `\P{M}` inside a class cannot become `[^...]`; the negation has to be written as ranges.
    ({"type": "string", "pattern": r"[\P{M}\p{M}]{1,10}"}, (lambda value: len(value) > 1,)),
    ({"type": "string", "pattern": r"^[\p{Alnum}]+$"}, (lambda value: len(value) > 1,)),
    ({"type": "string", "pattern": r"[\p{Zs}]"}, ()),
    ({"type": "string", "pattern": r"^[^-\p{Cc}][^\p{Cc}]{0,99}$"}, (lambda value: len(value) > 1,)),
    ({"type": "string", "pattern": r"^\p{Cc}\P{Cc}$"}, (lambda value: value[0] >= "\x7f",)),
    ({"type": "object", "patternProperties": {r"[\p{L}]+": {"type": "string"}}}, (lambda value: len(value) > 0,)),
    # A pattern nothing can be drawn against binds strings only; every other type stays available.
    ({"pattern": r"[\p{Greek}]+"}, (lambda value: isinstance(value, list), lambda value: isinstance(value, dict))),
    # `not` over a closed map requires a key the declared shape forbids; the draw must add one.
    (
        {
            "type": "object",
            "minProperties": 1,
            "properties": {"filter": {"type": "string"}},
            "not": {"additionalProperties": False, "properties": {"filter": {"type": "string"}}},
        },
        (lambda value: any(key != "filter" for key in value), lambda value: "filter" in value and len(value) > 1),
    ),
    (
        {"not": {"type": "object", "propertyNames": {"enum": ["a", "b"]}}},
        (
            lambda value: isinstance(value, dict) and any(key not in ("a", "b") for key in value),
            lambda value: not isinstance(value, dict),
        ),
    ),
    (
        {"not": {"type": "object", "additionalProperties": {"type": "string"}}},
        (lambda value: isinstance(value, dict) and any(not isinstance(item, str) for item in value.values()),),
    ),
    (
        {"not": {"type": "object", "propertyNames": {"pattern": "^a"}}},
        (lambda value: isinstance(value, dict) and any(not key.startswith("a") for key in value),),
    ),
    (
        {"not": {"type": "object", "patternProperties": {"^a": {"type": "integer"}}}},
        (
            lambda value: (
                isinstance(value, dict)
                and any(key.startswith("a") and isinstance(item, str) for key, item in value.items())
            ),
        ),
    ),
    # Without overlap no cross-pattern filter exists, so `#` values stay modeled.
    ({"type": "object", "patternProperties": {"^a": {"$ref": "#"}}}, ()),
    # Following the pointer gives the intersection back, so the draw is exact rather than filtered.
    (
        {
            "allOf": [
                {"$ref": "#/$defs/named"},
                {"type": "object", "required": ["age"], "properties": {"age": {"type": "integer"}}},
            ],
            "$defs": {
                "named": {
                    "type": "object",
                    "required": ["name"],
                    "properties": {"name": {"type": "string", "minLength": 1}},
                }
            },
        },
        (),
    ),
    # Each round follows one pointer, and its target points to the next.
    (
        {
            "allOf": [
                {"$ref": "#/$defs/outer"},
                {"type": "object", "required": ["c"], "properties": {"c": {"type": "boolean"}}},
            ],
            "$defs": {
                "outer": {
                    "allOf": [
                        {"$ref": "#/$defs/inner"},
                        {"type": "object", "required": ["b"], "properties": {"b": {"type": "integer"}}},
                    ]
                },
                "inner": {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}},
            },
        },
        (),
    ),
    # Every level includes the envelope, so a level drawn without it is invalid; build each position from both.
    (
        {
            "$defs": {
                "envelope": {
                    "anyOf": [
                        {"type": ["null", "boolean", "number", "string", "array"]},
                        {"type": "object", "required": ["location"], "properties": {"location": {"type": "string"}}},
                    ]
                },
                "api": {
                    "allOf": [{"$ref": "#/$defs/envelope"}],
                    "type": "object",
                    "required": ["payload"],
                    "properties": {"payload": {"type": "object", "properties": {"name": {"type": "string"}}}},
                },
            },
            "allOf": [{"$ref": "#/$defs/envelope"}],
            "type": "object",
            "required": ["api"],
            "properties": {"api": {"$ref": "#/$defs/api"}},
        },
        (),
    ),
    # Every date is also a string over one character, so only what `format` rejects belongs to a branch alone.
    (
        {
            "oneOf": [{"$ref": "#/$defs/dated"}, {"$ref": "#/$defs/text"}],
            "$defs": {"dated": {"type": "string", "format": "date"}, "text": {"type": "string", "minLength": 1}},
        },
        (),
    ),
    # The pattern only compiles under the size limit the rest of the engine raises.
    (
        {
            "$ref": "#/$defs/node",
            "$defs": {
                "node": {
                    "allOf": [
                        {"$ref": "#/$defs/node"},
                        {
                            "type": "object",
                            "properties": {"a": {"type": "string", "pattern": "^[\\s\\S]{1,100000}$"}},
                            "required": ["a"],
                        },
                    ]
                }
            },
        },
        (),
    ),
    # The pointer refers to a schema that is only that same pointer again, so nothing is ever asserted.
    ({"$ref": "#/$defs/node", "$defs": {"node": {"$ref": "#/$defs/node"}}}, ()),
    ({"type": "string", "pattern": r"^(?<major>0|[1-9]\d*)\.(?<minor>0|[1-9]\d*)\.(?<patch>0|[1-9]\d*)$"}, ()),
    # `ab` matches both patterns, so its value must be valid against both schemas at once.
    (
        {
            "type": "object",
            "patternProperties": {"^a": {"type": "integer", "multipleOf": 2}, "b$": {"minimum": 10}},
            "required": ["ab"],
        },
        (),
    ),
    # Values for a key both patterns match need an intersection the canonical algebra cannot express.
    (
        {
            "type": "object",
            "patternProperties": {
                "^a": {"type": "object", "patternProperties": {"^a": {"type": "null"}}},
                "a$": {"type": "object", "additionalProperties": {"type": "string"}, "patternProperties": {"x$": {}}},
            },
            "additionalProperties": False,
        },
        (lambda value: any(key.startswith("a") and key.endswith("a") for key in value),),
    ),
    # Following the pointer gives an intersection the canonical algebra cannot express.
    (
        {
            "allOf": [
                {"$ref": "#/$defs/item"},
                {"if": {"type": "null"}, "else": {"patternProperties": {"^a": {"type": "null"}}}},
            ],
            "$defs": {"item": {"allOf": [{"properties": {"a": {}}, "additionalProperties": {"const": None}}]}},
        },
        (),
    ),
    (
        {
            "allOf": [{"$ref": "#/$defs/item"}, {"oneOf": [{"$ref": "#/$defs/tagged"}, {"type": "string"}]}],
            "$defs": {
                "item": {"patternProperties": {"^a": {"type": "null"}}},
                "tagged": {"additionalProperties": {"const": None}, "patternProperties": {"^[bc]$": {"type": "null"}}},
            },
        },
        (),
    ),
    # `not` over a condition that is only partly a reference.
    (
        {
            "not": {"allOf": [{"const": {"a": 1}}, {"$ref": "#/$defs/named"}]},
            "$defs": {"named": {"type": "object", "required": ["a"]}},
        },
        (lambda value: isinstance(value, dict) and len(value) > 0, lambda value: isinstance(value, str)),
    ),
    # Every object satisfies `uniqueItems`, so the recursive branch adds nothing and negation leaves no reference.
    (
        {
            "not": {"$ref": "#/$defs/node"},
            "$defs": {
                "node": {
                    "type": "object",
                    "properties": {"a": {"anyOf": [{"$ref": "#/$defs/node"}, {"uniqueItems": True}]}},
                    "required": ["a"],
                }
            },
        },
        (lambda value: value is None, lambda value: isinstance(value, dict) and "a" in value),
    ),
    # Merging `not` into this many string properties gives an intersection the canonical algebra cannot express.
    (
        {
            "type": "object",
            "properties": {f"field{index}": {"type": "string"} for index in range(32)},
            "not": {"required": [f"field{index}" for index in range(32)]},
        },
        (),
    ),
]


# Not `ids=str`: pytest renders predicate tuples with memory addresses, so xdist workers collect different ids.
CANONICAL_CASE_IDS = [str(schema) for schema, _ in CANONICAL_CASES]


@pytest.mark.parametrize(("schema", "reaches"), CANONICAL_CASES, ids=CANONICAL_CASE_IDS)
def test_canonical_generation(schema, reaches):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(
        schema, validate_formats=True, pattern_options=FANCY_REGEX_OPTIONS
    ).is_valid

    # Health checks stay off: format draws discard pattern and length misses, and starved CI runners trip `too_slow`.
    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value


@pytest.mark.parametrize(
    "schema",
    [
        {"anyOf": [{"type": "integer"}, {"not": {"$ref": "#"}}]},
        {"not": {"allOf": [{"type": "object", "required": ["x"]}, {"$ref": "#"}]}},
        {"not": {"$ref": "#/$defs/a"}, "$defs": {"a": {"allOf": [{"type": "null"}, {"$ref": "#"}]}}},
        {
            "not": {"$ref": "#/$defs/node"},
            "$defs": {
                "node": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "object", "properties": {"next": {"$ref": "#/$defs/node"}}, "required": ["next"]},
                    ]
                }
            },
        },
    ],
    ids=["root-under-any-of", "root-under-all-of", "root-via-definition", "target-leads-back"],
)
def test_negated_pointer_cycle_never_unsound(schema):
    # A negation that refers further is evaluated at the depth it is reached from, so it must not decide what is drawn.
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(
        make_positive_strategy(
            schema, "test", ParameterLocation.BODY, None, GenerationConfig(), jsonschema_rs.Draft202012Validator
        ),
        max_examples=50,
    )
    def test(value):
        assert is_valid(value), value


def test_negated_cycle_accepts_nothing():
    # `not` over a schema that negates itself through a pointer rejects every value, objects included.
    schema = {
        "not": {"$ref": "#/$defs/node"},
        "$defs": {"node": {"not": {"allOf": [{"type": "object"}, {"$ref": "#/$defs/node"}]}}},
    }

    with pytest.raises(Unsatisfiable):

        @run_given(
            make_positive_strategy(
                schema, "test", ParameterLocation.BODY, None, GenerationConfig(), jsonschema_rs.Draft202012Validator
            ),
            max_examples=25,
        )
        def test(value):
            raise AssertionError(value)


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "#"},
        {"allOf": [{"$ref": "#"}]},
        {"$ref": "#/$defs/a", "$defs": {"a": {"$ref": "#"}}},
    ],
    ids=["direct", "all-of", "via-definition"],
)
def test_degenerate_root_cycle(schema):
    # A pure `#` cycle accepts everything the validator does.
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value


def test_pattern_properties_root_reference_overlap():
    # A name matched by both patterns must satisfy both schemas, `#` meaning the whole document.
    schema = {"type": "object", "patternProperties": {"^a": {"type": "integer"}, "a": {"$ref": "#"}}}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=50)
    def test(value):
        assert is_valid(value), value


def test_canonical_contains_conflicting_formats_never_unsound():
    # No string is both an ipv4 and a date; the filter must reject every draw, not pass one format-blind.
    schema = {
        "type": "array",
        "items": {"type": "string"},
        "contains": {"allOf": [{"format": "ipv4"}, {"format": "date"}]},
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema, validate_formats=True).is_valid

    with pytest.raises(Unsatisfiable):

        @run_given(built, max_examples=25)
        def test(value):
            assert is_valid(value), value


def test_canonical_conflicting_formats_never_unsound():
    # No string is both an ipv4 and a date; every driver's branch must reject every draw.
    schema = {"allOf": [{"type": "string", "format": "ipv4"}, {"type": "string", "format": "date"}]}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema, validate_formats=True).is_valid

    with pytest.raises(Unsatisfiable):

        @run_given(built, max_examples=25)
        def test(value):
            assert is_valid(value), value


@pytest.mark.parametrize(
    ("schema", "reaches"),
    [case for case in CANONICAL_CASES if case[1]],
    ids=[case_id for case_id, case in zip(CANONICAL_CASE_IDS, CANONICAL_CASES, strict=True) if case[1]],
)
def test_canonical_generation_reaches(schema, reaches):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    # High budget: each predicate looks for one specific value, not a property of every draw.
    for predicate in reaches:
        find_first(built, predicate, max_examples=1000)


def test_optional_properties_are_size_biased():
    # A coin flip per optional key includes half of them, compounding per nesting level into oversized payloads.
    schema = {
        "type": "object",
        "properties": {f"p{index}": {"type": "boolean"} for index in range(30)},
        "additionalProperties": False,
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    sizes = [len(value) for value in generate_many(built, 30)]

    assert sum(sizes) / len(sizes) < 10, sizes


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "minLength": 2000},
        {"type": "string", "minLength": 2000, "maxLength": 9000},
        # Negating an upper bound is where multi-kilobyte strings come from in practice.
        {"type": "string", "not": {"maxLength": 2000}},
    ],
    ids=["min-only", "min-and-max", "negated-max"],
)
def test_long_strings_are_padded(schema):
    # Drawing thousands of characters one at a time costs Hypothesis a bignum index per value.
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=10)
    def test(value):
        assert is_valid(value), value
        assert len(set(value)) <= 32, len(set(value))


# Health checks stay on: they stop runs whose smallest value takes most of the generation budget.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "pattern": "^[A-Z]+$", "minLength": 12000},
        {"type": "string", "pattern": "^[A-Z]{12000,}$"},
        {"type": "string", "pattern": "[A-Z]+", "minLength": 12000},
        {"type": "string", "pattern": "^[A-Z]+$", "minLength": 12000, "maxLength": 12008},
        {"type": "string", "pattern": "^[A-Z]+$", "minLength": 17000, "maxLength": 17000},
        {"type": "string", "pattern": "^(ab|cd){6000,}$"},
        {"type": "string", "pattern": "^([a-z]{100}){200,}$"},
        {"type": "string", "pattern": "^([a-z]{12000,}){2}$"},
        {"type": "string", "pattern": "^([a-z]{1,3}-){8000,}$"},
        {"type": "string", "pattern": "^[a-z]*[a-z0-9]{12000,}-(?:[A-Z]{12000,})?$"},
        {"type": "string", "pattern": "^[A-Z]+$", "minLength": 40000},
        {"type": "string", "pattern": "^(?:[0-9]|(?:[A-Z]{12000,}))$", "minLength": 2},
        {"type": "string", "pattern": "^(?=.*([0-9]))[a-z0-9]{6000,}$"},
    ],
    ids=[
        "min-length",
        "repeat-in-pattern",
        "unanchored",
        "narrow-range",
        "exact-length",
        "group",
        "nested-repeats",
        "long-repeat-in-long-repeat",
        "group-of-different-lengths",
        "several-repeats",
        "longer-than-buffer",
        "alternative",
        "lookahead",
    ],
)
def test_long_pattern_strings(schema):
    setup()
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema, pattern_options=FANCY_REGEX_OPTIONS).is_valid

    @settings(max_examples=5, deadline=None, database=None, phases=[Phase.generate])
    @given(built)
    def test(value):
        assert is_valid(value), len(value)

    test()


def test_short_strings_keep_their_variety():
    built = _canonical_strategy(
        {"type": "string", "minLength": 40}, GenerationConfig(), jsonschema_rs.Draft202012Validator
    )
    counts = [len(set(value)) for value in generate_many(built, 20)]

    assert max(counts) > 8, counts


# Larger than any countable size, so no collection can have it.
UNCOUNTABLE_NOUNS = 10**400


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "minItems": UNCOUNTABLE_NOUNS},
        {"type": "string", "minLength": UNCOUNTABLE_NOUNS},
        {"type": "object", "minProperties": UNCOUNTABLE_NOUNS},
    ],
    ids=["array", "string", "object"],
)
def test_uncountable_minimum_size_accepts_no_value(schema):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    assert built.is_empty


def test_string_min_length_past_what_fits_in_memory_accepts_no_value():
    # A gigabyte `minLength` is countable, and padding a string out to it would exhaust memory mid-draw.
    built = _canonical_strategy(
        {"type": "string", "minLength": 10**12}, GenerationConfig(), jsonschema_rs.Draft202012Validator
    )
    assert built.is_empty


UNFILLABLE_ELEMENT = {
    "type": "array",
    "items": {"type": "string"},
    "prefixItems": [{}],
    "uniqueItems": True,
    "contains": {"enum": [None]},
}


@pytest.mark.parametrize(
    "array_schema",
    [
        {"type": "array", "items": UNFILLABLE_ELEMENT, "maxItems": 1},
        {"type": "array", "items": UNFILLABLE_ELEMENT, "minItems": 1},
        {"type": "array", "items": UNFILLABLE_ELEMENT, "uniqueItems": True, "maxItems": 2},
    ],
    ids=["max-items", "min-items", "unique-items"],
)
def test_array_size_bounds_over_unfillable_element(array_schema):
    # Size bounds around an element nothing can fill still leave the empty array to draw.
    schema = {"type": "object", "properties": {"a": {}}, "unevaluatedProperties": array_schema}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=10)
    def test(value):
        assert is_valid(value), value


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "maxItems": UNCOUNTABLE_NOUNS},
        {"type": "string", "maxLength": UNCOUNTABLE_NOUNS},
        {"type": "object", "maxProperties": UNCOUNTABLE_NOUNS},
    ],
    ids=["array", "string", "object"],
)
def test_uncountable_maximum_size_leaves_values_unbounded(schema):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=10)
    def test(value):
        assert is_valid(value), value


@pytest.mark.parametrize("schema", CANONICAL_INTEGER_SCHEMAS, ids=str)
def test_canonical_integer_generation_emits_python_ints(schema):
    # `1.0` satisfies `type: integer` in JSON terms, so the validator alone would accept a float here.
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    @run_given(built, max_examples=10)
    def test(value):
        assert isinstance(value, int), value


def test_canonical_reference_is_not_inlined(ctx):
    # The strategy for one target is built once and shared; inlining would rebuild it for every pointer.
    definitions = {"text": {"type": "string", "minLength": 3}}
    properties = {f"p{index}": {"$ref": "#/$defs/text"} for index in range(20)}
    schema = {"type": "object", "properties": properties, "required": list(properties), "$defs": definitions}

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=10)
    def test(value):
        assert is_valid(value), value


RECURSIVE_SHAPES = [
    {"type": "object", "properties": {"child": {"$ref": "#/$defs/node"}, "name": {"type": "string"}}},
    # The value branches at every level.
    {"type": "array", "items": {"$ref": "#/$defs/node"}, "maxItems": 2},
    # Canonicalization cannot merge an `allOf` around a pointer.
    {"allOf": [{"$ref": "#/$defs/node"}, {"type": "object"}]},
    # The other branch is what ends the value.
    {
        "oneOf": [
            {"type": "integer"},
            {"type": "object", "required": ["a"], "properties": {"a": {"$ref": "#/$defs/node"}}},
        ]
    },
    # A pointer through a second schema and back.
    {"type": "object", "properties": {"other": {"$ref": "#/$defs/other"}}},
    # The array may stop before the pointer's position.
    {"type": "array", "prefixItems": [{"$ref": "#/$defs/node"}, {"type": "integer"}], "maxItems": 2},
    # Every undeclared key nests another level.
    {"type": "object", "additionalProperties": {"$ref": "#/$defs/node"}},
    {
        "type": "array",
        "prefixItems": [{"type": "string"}, {"$ref": "#/$defs/node"}],
        "items": {"$ref": "#/$defs/node"},
        "minItems": 1,
    },
    {
        "type": "object",
        "properties": {
            "kids": {
                "type": "array",
                "items": {"$ref": "#/$defs/node"},
                "contains": {"type": "object", "required": ["v"]},
            },
            "v": {"type": "integer"},
        },
    },
    {"type": "array", "prefixItems": [{"type": "integer"}], "items": {"$ref": "#/$defs/node"}, "uniqueItems": True},
    # A pointer among the positions that `maxContains` keeps from matching `contains`.
    {
        "type": "array",
        "items": {"anyOf": [{"$ref": "#/$defs/node"}, {"type": "integer"}]},
        "contains": {"type": "integer"},
        "maxContains": 1,
    },
]


@pytest.mark.parametrize("node", RECURSIVE_SHAPES, ids=[str(shape) for shape in RECURSIVE_SHAPES])
def test_canonical_recursion_is_drawn_at_any_depth(node):
    schema = {
        "$ref": "#/$defs/node",
        "$defs": {"node": node, "other": {"type": "object", "properties": {"back": {"$ref": "#/$defs/node"}}}},
    }

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    def depth(value):
        if isinstance(value, dict):
            return 1 + max((depth(item) for item in value.values()), default=0)
        if isinstance(value, list):
            return 1 + max((depth(item) for item in value), default=0)
        return 0

    # Inlining a pointer bounds how deep a value can go; keeping it as a reference does not.
    find_first(built, lambda value: depth(value) >= 3, max_examples=2000)


DEEP_RECURSIVE_SHAPES = [
    {
        "type": "object",
        "properties": {
            "left": {"$ref": "#/$defs/node"},
            "middle": {"$ref": "#/$defs/node"},
            "right": {"$ref": "#/$defs/node"},
            "name": {"type": "string"},
        },
    },
    {
        "type": "object",
        "properties": {"all": {"$ref": "#/$defs/list"}, "any": {"$ref": "#/$defs/list"}, "expr": {"type": "string"}},
        "additionalProperties": False,
        "allOf": [{"oneOf": [{"required": ["all"]}, {"required": ["any"]}, {"required": ["expr"]}]}],
    },
    {"anyOf": [{"type": "integer"}, {"type": "array", "items": {"$ref": "#/$defs/node"}, "minItems": 1}]},
    # Every name is needed to reach `minProperties`, the one leading back included.
    {
        "type": "object",
        "propertyNames": {"enum": ["other", "name"]},
        "properties": {"other": {"$ref": "#/$defs/other"}, "name": {"type": "string"}},
        "minProperties": 2,
    },
]


@pytest.mark.parametrize(
    "node",
    [*RECURSIVE_SHAPES, *DEEP_RECURSIVE_SHAPES],
    ids=[str(shape) for shape in [*RECURSIVE_SHAPES, *DEEP_RECURSIVE_SHAPES]],
)
def test_canonical_recursion_never_abandons_draws_at_max_depth(node):
    # Abandoned draws count against the filter health check and end a run with few examples.
    schema = {
        "$ref": "#/$defs/node",
        "$defs": {
            "node": node,
            "other": {"type": "object", "properties": {"back": {"$ref": "#/$defs/node"}}},
            "list": {
                "type": "object",
                "required": ["of"],
                "properties": {"of": {"type": "array", "items": {"$ref": "#/$defs/node"}, "minItems": 1}},
            },
        },
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    statistics = []

    with collector.with_value(statistics.append):
        # One draw in a hundred can run past the depth limit.
        @run_given(built, max_examples=100, derandomize=True, phases=[Phase.generate])
        def test(value):
            pass

    events = {
        event for stats in statistics for case in stats["generate-phase"]["test-cases"] for event in case["events"]
    }
    assert "gave up because: max depth exceeded" not in events


def test_canonical_recursion_shrinks_to_the_smallest_value():
    leaf = {
        "type": "object",
        "required": ["lit"],
        "properties": {"lit": {"type": "integer"}},
        "additionalProperties": False,
    }
    operation = {
        "type": "object",
        "required": ["op", "l", "r"],
        "properties": {"op": {"enum": ["+", "*"]}, "l": {"$ref": "#/$defs/e"}, "r": {"$ref": "#/$defs/e"}},
        "additionalProperties": False,
    }
    schema = {"$ref": "#/$defs/e", "$defs": {"e": {"oneOf": [leaf, operation]}}}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    def depth(value):
        if isinstance(value, dict):
            return 1 + max((depth(item) for item in value.values()), default=0)
        return 0

    # A cap only: the search stops at the first value deep enough, then shrinks it.
    found = find(
        built, lambda value: depth(value) >= 5, settings=settings(max_examples=2000, database=None, derandomize=True)
    )

    assert found == {
        "l": {"lit": 0},
        "op": "*",
        "r": {
            "l": {"lit": 0},
            "op": "*",
            "r": {"l": {"lit": 0}, "op": "*", "r": {"l": {"lit": 0}, "op": "*", "r": {"lit": 0}}},
        },
    }


def test_canonical_negated_recursive_additional_properties():
    schema = {
        "type": "object",
        "properties": {"value": {"not": {"$ref": "#/x-bundled/node"}}},
        "required": ["value"],
        "x-bundled": {"node": {"type": "object", "additionalProperties": {"$ref": "#/x-bundled/node"}}},
    }

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft4Validator)
    is_valid = jsonschema_rs.Draft4Validator(schema).is_valid

    @run_given(built, max_examples=10)
    def test(value):
        assert is_valid(value), value


DYNAMIC_RECURSIVE_SHAPES = [
    (
        jsonschema_rs.Draft202012Validator,
        {
            "$id": "https://example.com/dynamic-tree",
            "$dynamicAnchor": "node",
            "type": "object",
            "properties": {"child": {"$dynamicRef": "#node"}, "name": {"type": "string"}},
        },
    ),
    (
        jsonschema_rs.Draft201909Validator,
        {
            "$id": "https://example.com/recursive-tree",
            "$recursiveAnchor": True,
            "type": "object",
            "properties": {"child": {"$recursiveRef": "#"}, "name": {"type": "string"}},
        },
    ),
]


@pytest.mark.parametrize(
    ("validator_cls", "schema"), DYNAMIC_RECURSIVE_SHAPES, ids=["dynamic-anchor", "recursive-anchor"]
)
def test_canonical_dynamic_recursion_is_drawn_at_any_depth(validator_cls, schema):
    built = _canonical_strategy(schema, GenerationConfig(), validator_cls)
    is_valid = validator_cls(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    def depth(value):
        return 1 + depth(value["child"]) if isinstance(value, dict) and "child" in value else 0

    find_first(built, lambda value: depth(value) >= 3, max_examples=2000)


def test_canonical_all_of_with_a_pointer_back_into_the_value():
    # The cyclic branch cannot generate values, so the other one does and the cyclic one checks the result.
    schema = {
        "$ref": "#/$defs/node",
        "$defs": {
            "node": {
                "type": "object",
                "properties": {
                    "parent": {
                        "allOf": [
                            {"$ref": "#/$defs/node"},
                            {"type": "object", "required": ["tag"], "properties": {"tag": {"type": "string"}}},
                        ]
                    }
                },
            }
        },
    }

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    find_first(built, lambda value: "parent" in value, max_examples=1000)


def test_canonical_one_of_accepts_only_what_a_single_branch_takes():
    # Canonicalization keeps a `oneOf` over pointers, since merging a branch unrolls what it refers to.
    schema = {
        "oneOf": [{"$ref": "#/$defs/small"}, {"$ref": "#/$defs/large"}],
        "$defs": {"small": {"type": "integer", "maximum": 10}, "large": {"type": "integer", "minimum": 0}},
    }

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=50)
    def test(value):
        # Values both branches take belong to neither of them alone.
        assert is_valid(value), value

    # Both ends stay reachable; only the overlap between them is gone.
    find_first(built, lambda value: value < 0, max_examples=1000)
    find_first(built, lambda value: value > 10, max_examples=1000)


def test_canonical_one_of_branches_naming_draft_4_definitions():
    # Draft 4 keeps definitions under `definitions`, and the branches still have to find them.
    schema = {
        "oneOf": [{"$ref": "#/definitions/small"}, {"$ref": "#/definitions/large"}],
        "definitions": {"small": {"type": "integer", "maximum": 10}, "large": {"type": "integer", "minimum": 0}},
    }

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft4Validator)
    is_valid = jsonschema_rs.Draft4Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    find_first(built, lambda value: value < 0, max_examples=1000)
    find_first(built, lambda value: value > 10, max_examples=1000)


def test_canonical_one_of_beside_all_of_generates_the_values():
    # Drawing from the loose half and hoping the value falls inside a branch never succeeds.
    schema = {
        "type": "object",
        "required": ["mode"],
        "oneOf": [{"$ref": "#/$defs/scheduled"}, {"$ref": "#/$defs/onDemand"}],
        "$defs": {
            "scheduled": {"properties": {"mode": {"const": "scheduled"}}, "required": ["interval"]},
            "onDemand": {"properties": {"mode": {"const": "onDemand"}}},
        },
    }

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    find_first(built, lambda value: value["mode"] == "onDemand", max_examples=1000)


def test_canonical_array_shorter_than_the_positions_it_names():
    # Nothing has to fill a position the array never reaches.
    schema = {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "maxItems": 2}

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    find_first(built, lambda value: value == [], max_examples=1000)
    find_first(built, lambda value: len(value) == 1, max_examples=1000)
    find_first(built, lambda value: len(value) == 2, max_examples=1000)


def test_canonical_array_keeps_the_positions_min_items_requires():
    schema = {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "minItems": 2, "maxItems": 2}

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert len(value) == 2 and is_valid(value), value


META_INVALID_SCHEMAS = [
    ({"type": "str"}, "type"),
    ({"type": "string", "minLength": -1}, "minLength"),
    ({"type": "string", "maxLength": "10"}, "maxLength"),
    ({"type": "object", "required": "x"}, "required"),
    ({"multipleOf": -3}, "multipleOf"),
    ({"oneOf": []}, "oneOf"),
]


@pytest.mark.parametrize(
    ("schema", "keyword"), META_INVALID_SCHEMAS, ids=[str(schema) for schema, _ in META_INVALID_SCHEMAS]
)
def test_canonical_meta_invalid_schema_is_reported(schema, keyword):
    with pytest.raises(RejectedSchemaDefinition, match=f"Invalid `{keyword}` definition"):
        _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)


# Real-world patterns the validator rejects: `\w` as a range bound, `{,2}` and `\Z`.
UNCOMPILABLE_PATTERNS = [
    r"^[\w-.+]+@[\w-.+]+$",
    r"^(?:[a-z]{,2})$",
    r"\A[A-F0-9]{12}\Z",
]


@pytest.mark.parametrize("pattern", UNCOMPILABLE_PATTERNS)
def test_canonical_pattern_the_validator_cannot_compile_is_reported(pattern):
    with pytest.raises(InvalidRegexPattern):
        _canonical_strategy({"type": "string", "pattern": pattern}, GenerationConfig(), jsonschema_rs.Draft4Validator)


def test_canonical_pattern_naming_a_character_outside_the_alphabet(ctx):
    # `from_regex` rejects a pattern containing a character the alphabet excludes; its other values still draw.
    schema = {"type": "string", "pattern": "^[\\x85a-z]{1,10}$"}
    matches = re.compile("^[\x85a-z]{1,10}$").fullmatch

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    @run_given(built, max_examples=25)
    def test(value):
        assert matches(value), value

    find_first(built, lambda value: len(value) > 1, max_examples=1000)


# The validator counts a few non-ASCII spaces, like U+00A0, as `\s`.
@pytest.mark.parametrize("pattern", ["^\\S+$", "^[\\S \\n]+$", "^[^\\s]+$"])
def test_canonical_pattern_non_whitespace_class_draws_no_validator_whitespace(pattern):
    schema = {"type": "string", "pattern": pattern}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft4Validator)
    is_valid = jsonschema_rs.Draft4Validator(schema).is_valid

    with pytest.raises(NoSuchExample):
        # The excluded value is rare, so a small budget would pass without looking.
        find_first(built, lambda value: not is_valid(value), max_examples=1000)


def test_canonical_object_min_properties_over_values_that_cannot_be_drawn():
    # Every property would need a value, and the only available schema accepts none.
    schema = {
        "type": "object",
        "additionalProperties": {"$ref": "#/$defs/node"},
        "minProperties": 1,
        "$defs": {"node": {"type": "object", "required": ["child"], "properties": {"child": {"$ref": "#/$defs/node"}}}},
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    with pytest.raises(Unsatisfiable):
        find_first(built, lambda value: True, max_examples=50)


def test_canonical_reference_with_no_finite_value_accepts_nothing():
    # Every instance would need a child, and so would that child.
    schema = {
        "$ref": "#/$defs/node",
        "$defs": {"node": {"type": "object", "required": ["child"], "properties": {"child": {"$ref": "#/$defs/node"}}}},
    }

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    assert built.is_empty


SCRIPT_PATTERN_SCHEMAS = [
    {"type": "string", "pattern": r"\p{Greek}"},
    {"type": "string", "pattern": r"\p{Cyrillic}"},
    {"type": "object", "patternProperties": {"^a": {"type": "string", "pattern": r"\p{Greek}"}}},
    {"anyOf": [{"type": "string", "pattern": r"\p{Greek}"}, {"type": "string", "pattern": r"\p{Cyrillic}"}]},
]


@pytest.mark.parametrize("schema", SCRIPT_PATTERN_SCHEMAS, ids=[str(schema) for schema in SCRIPT_PATTERN_SCHEMAS])
def test_canonical_script_property_patterns(schema):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema, pattern_options=FANCY_REGEX_OPTIONS).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value


def test_canonical_unknown_script_property_is_named():
    # No class lists this script's characters, and the pattern is what the user has to change.
    schema = {"type": "string", "pattern": r"\p{Tibetan}"}

    with pytest.raises(UnsupportedRegexPattern, match=r"Tibetan"):
        _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)


# Only Draft 7 asserts content keywords and keeps them in the canonical view; 2020-12 drops them as annotations.
CONTENT_STRING_CASES = [
    (
        {"type": "string", "contentEncoding": "base64"},
        (lambda value: len(b64decode(value, validate=True)) > 2,),
    ),
    (
        {"type": "string", "contentMediaType": "application/json"},
        (lambda value: isinstance(json.loads(value), dict) and len(json.loads(value)) > 0,),
    ),
    (
        {"type": "string", "contentEncoding": "base64", "minLength": 8},
        (lambda value: len(value) > 8,),
    ),
    # A pattern applies to the encoded text.
    (
        {"type": "string", "contentEncoding": "base64", "pattern": "^[A-Za-z0-9+/=]*$"},
        (lambda value: len(b64decode(value, validate=True)) > 2,),
    ),
    (
        {"type": "string", "contentMediaType": "application/json", "pattern": "^\\{"},
        (lambda value: len(json.loads(value)) > 0,),
    ),
    (
        {"type": "string", "contentEncoding": "base64", "contentMediaType": "application/json"},
        (lambda value: isinstance(json.loads(b64decode(value, validate=True)), dict),),
    ),
    # Separate branches both apply to the string as written.
    (
        {"type": "string", "allOf": [{"contentEncoding": "base64"}, {"contentMediaType": "application/json"}]},
        (lambda value: json.loads(value) is not None,),
    ),
]


CONTENT_STRING_CASE_IDS = [str(schema) for schema, _ in CONTENT_STRING_CASES]


@pytest.mark.parametrize(("schema", "reaches"), CONTENT_STRING_CASES, ids=CONTENT_STRING_CASE_IDS)
def test_canonical_content_string_generation(schema, reaches):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft7Validator)
    is_valid = jsonschema_rs.Draft7Validator(schema, validate_formats=True).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    for predicate in reaches:
        find_first(built, predicate, max_examples=1000)


def test_canonical_number_generation_without_representable_values():
    built = _canonical_strategy(
        {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 5e-324},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    with pytest.raises(Unsatisfiable):
        find_first(built, lambda _: True, max_examples=10)


def test_canonical_number_excluding_integers_under_draft4():
    # Draft 4 excludes integers on the leaf itself; on a half-integer grid every other point is a whole number.
    schema = {"type": "number", "multipleOf": 0.5, "minimum": 0, "maximum": 5, "not": {"type": "integer"}}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft4Validator)
    is_valid = jsonschema_rs.Draft4Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    find_first(built, lambda value: value > 4, max_examples=1000)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "number", "minimum": 10**18 + 1, "maximum": 10**18 + 50, "not": {"multipleOf": 2}},
        {"type": "number", "minimum": 10**400, "not": {"multipleOf": 2}},
    ],
    ids=["between-floats", "past-float-range"],
)
def test_canonical_number_without_floats_excludes_divisors_under_draft4(schema):
    # Draft 4 keeps such ranges as one `number` leaf, so only integers are drawn and they must skip excluded multiples.
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft4Validator)
    is_valid = jsonschema_rs.Draft4Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value


@pytest.mark.parametrize("pattern", ["[\\d\\D]", "[\\s\\S]", "[\\w\\W]"], ids=["digit", "space", "word"])
def test_negated_pattern_matching_every_character(pattern):
    # The negated class matches no character, so the draw stops here instead of failing on an empty alphabet.
    schema = {"type": "string", "minLength": 1, "not": {"pattern": pattern}}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    with pytest.raises(Unsatisfiable):
        find_first(built, lambda _: True, max_examples=10)


@pytest.mark.parametrize(
    ("schema", "validator_cls"),
    [
        # Every common multiple of the first two is a multiple of the excluded one.
        (
            {
                "type": "integer",
                "allOf": [{"multipleOf": 1e308}, {"multipleOf": 3e307}, {"not": {"multipleOf": 3e307}}],
            },
            jsonschema_rs.Draft202012Validator,
        ),
        ({"type": "number", "multipleOf": 2, "not": {"type": "integer"}}, jsonschema_rs.Draft4Validator),
        (
            {"type": "string", "pattern": "^(?=.*[0-9])[a-z0-9]{8,}$", "maxLength": 5},
            jsonschema_rs.Draft202012Validator,
        ),
    ],
    ids=["excluded-multiples", "non-integer-multiple-of-integer", "pattern-longer-than-max-length"],
)
def test_canonical_contradicting_keywords_accept_nothing(schema, validator_cls):
    # Canonicalization misses these contradictions; an empty strategy ends the search before any draw is discarded.
    assert _canonical_strategy(schema, GenerationConfig(), validator_cls).is_empty


def test_canonical_integer_grid_without_a_multiple_in_range():
    # No integer between 1 and 2.5 is a multiple of 1.5, and canonicalization does not rule it out.
    schema = {"type": "integer", "minimum": 1, "maximum": 2.5, "multipleOf": 1.5}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    with pytest.raises(Unsatisfiable):
        find_first(built, lambda _: True, max_examples=10)


@pytest.mark.parametrize(
    ("schema", "rejected"),
    [
        # The nearest float to the merged bound converts back to the excluded bound.
        (
            {"type": "number", "multipleOf": 1e-20, "exclusiveMinimum": int(1e25), "maximum": 1e308},
            1e25,
        ),
        # The nearest float to the maximum holds an integer above it.
        (
            {"type": "number", "minimum": 0.1, "maximum": int(1.2345678901234568e29) - 1},
            1.2345678901234568e29,
        ),
    ],
    ids=["bound-off-the-float-grid", "bound-above-the-float-grid"],
)
def test_canonical_number_never_writes_a_rejected_bound(schema, rejected):
    assert not jsonschema_rs.Draft202012Validator(schema).is_valid(rejected)

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(built, max_examples=100)
    def test(value):
        assert is_valid(value), value


def test_canonical_number_above_the_float_range():
    # No float passes the bound, but the integers above it are still JSON numbers.
    schema = {"type": "number", "exclusiveMinimum": sys.float_info.max}

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=20)
    def test(value):
        assert isinstance(value, int)
        assert is_valid(value), value


def test_canonical_object_prefers_documented_keys_for_min_properties():
    schema = {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "minProperties": 2}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    @run_given(built, max_examples=50)
    def test(value):
        assert {"a", "b"} <= set(value), value


CLOSED_OBJECT_SCHEMAS = [
    ({"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False}, {"a"}),
    (
        {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "string"}},
            "required": ["a"],
            "additionalProperties": False,
        },
        {"a", "b"},
    ),
    # Names the schema accepts without constraining their values.
    ({"type": "object", "propertyNames": {"enum": ["a", "z"]}}, {"a", "z"}),
    ({"type": "object", "propertyNames": {"const": "a"}}, {"a"}),
    (
        {"type": "object", "properties": {"a": {"type": "integer"}}, "propertyNames": {"enum": ["a", "z"]}},
        {"a", "z"},
    ),
]


@pytest.mark.parametrize(
    ("schema", "allowed"),
    CLOSED_OBJECT_SCHEMAS,
    ids=["closed", "closed-with-required", "names-enum", "names-const", "names-beyond-properties"],
)
def test_canonical_closed_object_generation(schema, allowed):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.validator_for(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert set(value) <= allowed, value
        assert is_valid(value), value


def test_canonical_closed_object_reaches_every_allowed_name():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "string"}},
        "required": ["a"],
        "additionalProperties": False,
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    find_first(built, lambda value: set(value) == {"a", "b"}, max_examples=1000)


def test_canonical_object_unsatisfiable_when_required_name_is_not_allowed():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "integer"}},
        "required": ["b"],
        "additionalProperties": False,
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    assert built.is_empty


INEXPRESSIBLE_OBJECT_NEGATIONS = [
    # Draft 7 asserts content keywords, and no schema describes the values they reject.
    (
        {"not": {"type": "object", "propertyNames": {"contentEncoding": "base64"}}},
        jsonschema_rs.Draft7Validator,
    ),
    ({"not": {"type": "object", "additionalProperties": {"const": [1]}}}, jsonschema_rs.Draft202012Validator),
    (
        {
            "not": {
                "type": "object",
                "additionalProperties": {
                    "anyOf": [
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["kind", f"{kind}_value"],
                            "properties": {
                                "kind": {"type": "string", "enum": [kind]},
                                f"{kind}_value": {"type": "string", **value_format},
                            },
                        }
                        for kind, value_format in (
                            ("int", {"format": "int32"}),
                            ("string", {}),
                            ("bytes", {"format": "byte"}),
                        )
                    ]
                },
            }
        },
        jsonschema_rs.Draft4Validator,
    ),
]


@pytest.mark.parametrize(
    ("schema", "validator_cls"),
    INEXPRESSIBLE_OBJECT_NEGATIONS,
    ids=[str(schema) for schema, _ in INEXPRESSIBLE_OBJECT_NEGATIONS],
)
def test_canonical_object_negation_inexpressible_as_a_schema(schema, validator_cls):
    built = _canonical_strategy(schema, GenerationConfig(), validator_cls)
    is_valid = validator_cls(schema, validate_formats=True, pattern_options=FANCY_REGEX_OPTIONS).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    # `contains` applies only to objects; the other branches are values of other types.
    find_first(
        built,
        lambda value: isinstance(value, dict) and bool(value),
        max_examples=1000,
    )


def test_canonical_object_respects_alphabet():
    built = _canonical_strategy(
        {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
        GenerationConfig(allow_x00=False, codec="ascii"),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=25)
    def test(value):
        for key, item in value.items():
            assert "\x00" not in key
            key.encode("ascii")
            if isinstance(item, str):
                assert "\x00" not in item


@pytest.mark.parametrize(
    ("type_name", "accepted", "rejected"),
    [
        ("null", [None], [False, 0, "", [], {}]),
        ("boolean", [True, False], [None, 0, 1, "", [], {}]),
        # `True == 1` in Python, but `true` is not a JSON number.
        ("integer", [0, 1, -3], [None, True, False, 1.5, "1", [], {}]),
        ("number", [0, 1, -3, 1.5], [None, True, False, "1", [], {}]),
        ("string", ["", "a"], [None, True, 1, [], {}]),
        ("array", [[], [1]], [None, True, 1, "", {}]),
        ("object", [{}, {"a": 1}], [None, True, 1, "", []]),
    ],
)
def test_typed_group_checks(type_name, accepted, rejected):
    # No canonical body accepts a value outside its type, so the guard never fires and only this test pins the table.
    check = strategy._TYPE_CHECKS[type_name]
    assert all(check(value) for value in accepted)
    assert not any(check(value) for value in rejected)


def test_arbitrary_json_repr_stays_cheap():
    # Hypothesis renders the strategy on error paths, and a nested unrestricted JSON value doubles that per level.
    assert len(repr(strategy._anything_for(Alphabet()))) < 30_000


def test_canonical_typed_group_keeps_the_type():
    # Draft 4 reads `enum` without a type check, so the type applies on top of whatever the body accepts.
    schema = {"type": "integer", "oneOf": [{"enum": [1, "a"]}, {"enum": [2, None]}]}
    canonical_schema = jsonschema_rs.canonicalize(schema, draft=jsonschema_rs.Draft4)
    assert canonical_schema.kind is canonical.CanonicalKind.TYPED_GROUP
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft4Validator)
    is_valid = jsonschema_rs.Draft4Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    find_first(built, lambda value: value == 2, max_examples=1000)


UNSATISFIABLE_ARRAY_SCHEMAS = [
    # `contains` allows 100 different values.
    {
        "type": "array",
        "contains": {"type": "integer", "minimum": 0, "maximum": 99},
        "minContains": 150,
        "uniqueItems": True,
    },
    # No item can avoid matching `contains`, and `maxContains` allows fewer matches than `minItems` needs.
    {
        "type": "array",
        "items": {"type": "string", "pattern": "^a{5,}$"},
        "contains": {"minLength": 3},
        "maxContains": 1,
        "minItems": 3,
    },
    # Every position matches, so `maxContains` and the lower size bound cannot both hold.
    {
        "type": "array",
        "items": {"type": "integer"},
        "contains": {"type": "integer"},
        "maxContains": 2,
        "minItems": 4,
    },
    # Two distinct values are required from a set holding one.
    {"type": "array", "contains": {"const": 7}, "minContains": 2, "uniqueItems": True},
    # No string is both that long and that short, so nothing can match `contains`.
    {"type": "array", "contains": {"type": "string", "pattern": "^(?=.*[0-9])[a-z0-9]{8,}$", "maxLength": 5}},
    # `contains` accepts two values, but only one of them is valid against `items`.
    {
        "type": "array",
        "items": {"type": "string"},
        "contains": {"enum": [1, "a"]},
        "minContains": 2,
        "uniqueItems": True,
    },
    # The prefix position and both `contains` elements together exceed `maxItems`.
    {
        "type": "array",
        "prefixItems": [{"type": "integer"}],
        "items": {"type": "string"},
        "allOf": [{"contains": {"const": "A"}}, {"contains": {"const": "B"}}],
        "maxItems": 2,
    },
    # The tail runs out of distinct values below `minItems`, and the excluded match cannot fill in.
    {
        "type": "array",
        "items": {"enum": [1, 2, 3]},
        "contains": {"const": 2},
        "minContains": 0,
        "maxContains": 0,
        "minItems": 3,
        "uniqueItems": True,
    },
    # The prefix stops where its values run out, leaving `contains` no position to match.
    {
        "type": "array",
        "prefixItems": [{"enum": [1, 2]}, {"enum": [1, 2]}, {"enum": [1, 2]}],
        "uniqueItems": True,
        "contains": {"const": 9},
    },
    # The prefix stops at two positions, and nothing may follow it to reach the third.
    {
        "type": "array",
        "prefixItems": [{"enum": [1, 2]}, {"enum": [1, 2]}, {"enum": [1, 2]}],
        "contains": {"type": "integer"},
        "minItems": 3,
        "uniqueItems": True,
    },
    # Two positions pinned to one value; only a subset of the three-value prefix shows the clash.
    {
        "type": "array",
        "prefixItems": [{"const": 1}, {"const": 1}, {"enum": [2, 3]}],
        "uniqueItems": True,
        "minItems": 3,
    },
    # Only `[]` is valid against both `items` and `contains`, and `uniqueItems` allows it once.
    {
        "type": "array",
        "items": {"type": "array", "items": {"type": "array", "minItems": 1}},
        "uniqueItems": True,
        "contains": {"type": "array", "prefixItems": [{"type": "null"}]},
        "minContains": 2,
    },
    # Every position must match the pattern and one must not; behind a reference this survives canonicalization.
    {
        "$defs": {"tag": {"type": "string", "pattern": "^a+$", "maxLength": 8}},
        "type": "array",
        "items": {"$ref": "#/$defs/tag"},
        "minItems": 1,
        "not": {"items": {"$ref": "#/$defs/tag"}},
    },
    # Only the integer `999999999999999999` fits, as no float lies between the bounds.
    {
        "type": "array",
        "items": {"type": "number", "minimum": 999_999_999_999_999_999, "exclusiveMaximum": 1e18},
        "uniqueItems": True,
        "minItems": 2,
    },
    {
        "type": "array",
        "prefixItems": [{"type": "integer"}],
        "items": {"type": "number", "minimum": 999_999_999_999_999_999, "exclusiveMaximum": 1e18},
        "uniqueItems": True,
        "minItems": 3,
    },
]


def test_canonical_object_violations_leave_no_room_under_max_properties():
    # Each violation needs its own fresh key, so `maxProperties` must fit both; canonicalization does not see that.
    schema = {
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
        "required": ["a", "b"],
        "maxProperties": 2,
        "allOf": [
            {"not": {"additionalProperties": {"type": "string"}}},
            {"not": {"propertyNames": {"pattern": "^q"}}},
        ],
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    assert built.is_empty


def test_grid_point_past_the_float_range_is_not_a_json_value():
    # The stand-in must not be `null`: these schemas reject it, yet it would serialize if it leaked past the filter.
    value = strategy._fraction_to_json_number(Fraction(10**400) / 3)
    assert value is strategy._UNREPRESENTABLE
    assert not isinstance(value, (int, float, str, bool, list, dict))
    assert value is not None


@pytest.mark.parametrize("schema", UNSATISFIABLE_ARRAY_SCHEMAS, ids=str)
def test_canonical_array_accepts_nothing(schema):
    # Canonicalization misses these contradictions; laying out the positions finds them and yields an empty strategy.
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    assert built.is_empty


HEAVY_OBJECT = {
    "type": "object",
    "properties": {name: {"type": "string", "minLength": 5} for name in "abcde"},
    "required": list("abcde"),
}


# Every element uses several choices, so a `minItems` well under the buffer size can still outgrow one draw.
@pytest.mark.parametrize(
    ("items", "min_items"),
    [(True, 8000), (HEAVY_OBJECT, 1000), ({"type": "integer", "minimum": 3}, 16000)],
    ids=["any", "object", "integer"],
)
def test_canonical_array_reaches_min_items_past_what_one_draw_fits(items, min_items):
    setup()
    schema = {"type": "array", "items": items, "minItems": min_items, "maxItems": min_items + 5}
    value = examples.generate_one(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator))
    assert jsonschema_rs.Draft202012Validator(schema).is_valid(value)


DATE_TIME = {"type": "string", "format": "date-time"}


def _object_with(count, value):
    names = [f"p{index}" for index in range(count)]
    return {"type": "object", "properties": dict.fromkeys(names, value), "required": names}


OBJECT_WITH_ID = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
UNIQUE_INTEGERS = {"type": "array", "items": {"type": "integer"}, "uniqueItems": True, "minItems": 1000}


# All values of a test case share one budget, so lists that fit alone can outgrow it together.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "items": {"type": "string"}, "minItems": 1000},
        {"type": "array", "items": HEAVY_OBJECT, "minItems": 1000, "maxItems": 1000},
        {"type": "array", "prefixItems": [{"type": "string"}], "items": HEAVY_OBJECT, "minItems": 1000},
        {"type": "array", "contains": HEAVY_OBJECT, "minContains": 1000},
        {"type": "array", "uniqueItems": True, "minItems": 1000},
        UNIQUE_INTEGERS,
        {"type": "array", "items": {"type": "string"}, "uniqueItems": True, "minItems": 1000},
        {
            "type": "array",
            "items": {"type": "integer", "minimum": 0, "maximum": 1000000},
            "uniqueItems": True,
            "minItems": 1000,
        },
        {"type": "array", "items": {"enum": list(range(3000))}, "uniqueItems": True, "minItems": 3000},
        {
            "type": "array",
            "items": {"type": "integer", "minimum": 0, "maximum": 5999, "multipleOf": 2},
            "uniqueItems": True,
            "minItems": 3000,
        },
        {"type": "array", "items": {**UNIQUE_INTEGERS, "minItems": 100}, "uniqueItems": True, "minItems": 100},
        {"type": "object", "minProperties": 1000, "additionalProperties": {"type": "string"}},
    ],
    ids=[
        "strings",
        "exact-length",
        "after-prefix",
        "contains",
        "unique",
        "unique-integers",
        "unique-strings",
        "unique-integers-in-range",
        "every-enum-value",
        "every-integer-in-range",
        "nested-unique",
        "properties",
    ],
)
def test_canonical_long_lists_fit_into_one_value_together(schema):
    setup()
    names = list("abcdef")
    schema = {"type": "object", "properties": dict.fromkeys(names, schema), "required": names}

    @given(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator))
    @settings(max_examples=5, database=None, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    def test(value):
        assert jsonschema_rs.Draft202012Validator(schema).is_valid(value)

    test()


@pytest.mark.parametrize(
    ("is_unique", "another"),
    [(False, {"type": "string"}), (True, {"type": "string"}), (True, {**UNIQUE_INTEGERS, "minItems": 100})],
    ids=["repeated", "unique", "unique-beside-another-long-list"],
)
def test_canonical_long_recursive_lists_are_generated(is_unique, another):
    setup()
    node = {
        "type": "object",
        "properties": {"another": another, "children": {"$ref": "#/$defs/children"}},
        "required": ["another"],
    }
    children = {"type": "array", "items": {"$ref": "#/$defs/node"}, "minItems": 100, "uniqueItems": is_unique}
    schema = {"$ref": "#/$defs/children", "$defs": {"node": node, "children": children}}
    values = generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 10)
    assert any("children" in item for value in values for item in value)
    assert all(map(jsonschema_rs.Draft202012Validator(schema).is_valid, values))


# While items of `first` are drawn, `second` cannot nest `first` and has too few items; elsewhere it has enough.
def test_canonical_long_lists_that_nest_each_other_are_generated():
    setup()

    def unique_objects(properties):
        items = {"type": "object", "properties": properties, "additionalProperties": False}
        return {"type": "array", "items": items, "uniqueItems": True, "minItems": 65}

    first = unique_objects({"second": {"$ref": "#/$defs/second"}, "numbers": {**UNIQUE_INTEGERS, "minItems": 65}})
    second = unique_objects({"first": {"$ref": "#/$defs/first"}})
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/first"}, "b": {"$ref": "#/$defs/second"}},
        "required": ["a", "b"],
        "$defs": {"first": first, "second": second},
    }
    values = generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 1)
    assert all(map(jsonschema_rs.Draft202012Validator(schema).is_valid, values))


def test_canonical_long_list_beyond_its_different_values():
    setup()
    # The pattern matches 81 strings.
    schema = {
        "type": "array",
        "items": {"type": "string", "pattern": "^[a-c]{4}$"},
        "uniqueItems": True,
        "minItems": 82,
    }
    with pytest.raises(Unsatisfiable):
        generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 1)


@pytest.mark.parametrize(
    ("items", "min_items"),
    [
        ({"type": "array", "items": {"type": "null"}, "minItems": 100}, 30000),
        (UNIQUE_INTEGERS, 3000),
        ({"type": "array", "prefixItems": [{"type": "array", "minItems": 1000}] * 100, "minItems": 100}, 60),
    ],
    ids=["repeated", "unique", "tuples"],
)
def test_canonical_long_lists_with_millions_of_values_are_refused(items, min_items):
    setup()
    schema = {"type": "array", "items": items, "minItems": min_items, "uniqueItems": items is UNIQUE_INTEGERS}

    @given(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator))
    @settings(database=None, deadline=None)
    def test(value):
        raise NotImplementedError

    with pytest.raises(FailedHealthCheck, match="smallest natural"):
        test()


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "items": OBJECT_WITH_ID, "minItems": 100},
        {"type": "array", "items": OBJECT_WITH_ID, "minItems": 100, "uniqueItems": True},
        {"type": "object", "additionalProperties": OBJECT_WITH_ID, "minProperties": 100},
        _object_with(3000, OBJECT_WITH_ID),
    ],
    ids=["repeated", "unique", "properties", "required-properties"],
)
def test_canonical_long_list_items_are_edited_independently(schema):
    setup()
    first, second = generate_many(
        _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 2
    )
    first, second = (list(value.values()) if isinstance(value, dict) else value for value in (first, second))
    for item in first:
        item["edited"] = True
    assert not any("edited" in item for item in second)
    assert len({id(item) for item in first}) == len(first)


def test_canonical_long_lists_vary_between_values():
    setup()
    schema = {"type": "array", "items": {"type": "integer"}, "uniqueItems": True, "minItems": 100}
    values = generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 10)
    assert len({frozenset(value) for value in values}) > 5
    assert len({len(value) for value in values}) > 1


def test_canonical_long_lists_hold_varied_items():
    setup()
    schema = {"type": "array", "items": {"type": "string"}, "minItems": 1000}
    values = generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 40)
    assert median(len(set(value)) for value in values) > 20


PROPERTY_NAMES = [f"p{index}" for index in range(3000)]
PAIRS_NESTED_IN_PAIRS = {"type": "integer"}
for _ in range(12):
    PAIRS_NESTED_IN_PAIRS = {"type": "array", "items": PAIRS_NESTED_IN_PAIRS, "minItems": 2}


# None of these values is large by itself, but they share one budget.
@pytest.mark.parametrize(
    "schema",
    [
        _object_with(1000, DATE_TIME),
        {"type": "object", "required": PROPERTY_NAMES},
        {"type": "object", "propertyNames": {"enum": PROPERTY_NAMES}, "minProperties": 3000},
        {**_object_with(3000, {"type": "string"}), "required": [], "minProperties": 1500},
        {"type": "array", "prefixItems": [DATE_TIME] * 1000, "minItems": 1000},
        _object_with(60, _object_with(60, {"type": "string"})),
        _object_with(60, {"type": "object", "minProperties": 60}),
        _object_with(60, {"type": "object", "propertyNames": {"enum": PROPERTY_NAMES[:99]}, "minProperties": 60}),
        _object_with(60, {"type": "array", "prefixItems": [{"type": "string"}] * 60, "minItems": 60}),
        {
            "type": "array",
            "items": {**_object_with(60, {"type": "string"}), "additionalProperties": False},
            "minItems": 60,
            "uniqueItems": True,
        },
        {"type": "array", "prefixItems": [HEAVY_OBJECT] * 100, "minItems": 100, "uniqueItems": True},
        {"type": "array", "items": {"type": "array", "items": DATE_TIME, "minItems": 60}, "minItems": 60},
        _object_with(60, {"type": "array", "items": DATE_TIME, "minItems": 60, "uniqueItems": True}),
        PAIRS_NESTED_IN_PAIRS,
    ],
    ids=[
        "properties",
        "names-without-schemas",
        "every-listed-name",
        "half-of-optional-properties",
        "tuple",
        "objects-in-object",
        "extra-properties-in-object",
        "listed-names-in-object",
        "tuples-in-object",
        "objects-in-unique-array",
        "unique-tuple",
        "arrays-in-array",
        "unique-arrays-in-object",
        "deeply-nested-arrays",
    ],
)
def test_canonical_many_required_values_fit_into_one_value(schema):
    setup()

    @given(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator))
    @settings(max_examples=10, database=None, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    def test(value):
        assert jsonschema_rs.Draft202012Validator(schema).is_valid(value)

    test()


def test_canonical_every_required_property_varies():
    setup()
    schema = _object_with(1000, DATE_TIME)
    values = generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 50)
    assert [name for name in schema["required"] if len({value[name] for value in values}) == 1] == []


def test_canonical_every_optional_property_is_present_and_absent():
    setup()
    schema = {
        **_object_with(200, {"type": "null"}),
        "required": [],
        "minProperties": 100,
        "additionalProperties": False,
    }
    values = generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 50)
    present = Counter(name for value in values for name in value)
    assert [name for name in schema["properties"] if not 0 < present[name] < len(values)] == []


def test_canonical_required_properties_that_nest_the_same_object():
    setup()
    schema = _object_with(100, {"anyOf": [{"type": "null"}, {"$ref": "#"}]})
    values = generate_many(_canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator), 10)
    assert all(map(jsonschema_rs.Draft202012Validator(schema).is_valid, values))
    assert any(nested is not None for value in values for nested in value.values())


def test_canonical_array_min_contains_beyond_what_hypothesis_draws():
    # Nothing looser to filter, so the operation reports it; a strategy per required position would take gigabytes.
    with pytest.raises(InvalidSchema, match="5000000 required elements"):
        _canonical_strategy(
            {"type": "array", "items": {"type": "integer"}, "contains": {"const": 7}, "minContains": 5000000},
            GenerationConfig(),
            jsonschema_rs.Draft202012Validator,
        )


def test_canonical_array_contains_is_satisfied_without_filtering():
    # The `contains` element is placed, not filtered for, so a value `items` rarely generates still appears.
    built = _canonical_strategy(
        {"type": "array", "items": {"type": "integer"}, "contains": {"const": 7654321}},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=25)
    def test(value):
        assert 7654321 in value, value


def test_canonical_array_min_contains_places_every_required_element():
    built = _canonical_strategy(
        {"type": "array", "items": {"type": "string"}, "contains": {"const": "A"}, "minContains": 3},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=25)
    def test(value):
        assert value.count("A") >= 3, value


def test_canonical_array_max_contains_uses_non_matching_filler():
    built = _canonical_strategy(
        {
            "type": "array",
            "items": {"type": "integer"},
            "contains": {"minimum": 10},
            "minContains": 2,
            "maxContains": 3,
            "minItems": 5,
        },
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=25)
    def test(value):
        assert sum(item >= 10 for item in value) == 2, value


def test_canonical_array_unique_items_separates_booleans_from_numbers():
    # `true` and `1` are distinct JSON values, so both may sit in the same unique array.
    built = _canonical_strategy(
        {"type": "array", "items": True, "uniqueItems": True, "minItems": 2},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    find_first(
        built,
        lambda value: any(item is True for item in value) and 1 in value,
        max_examples=2000,
    )


def test_canonical_array_unique_items_merges_equal_numbers():
    # `1` and `1.0` are the same JSON value and must never share an array.
    built = _canonical_strategy(
        {"type": "array", "items": {"type": "number"}, "uniqueItems": True, "minItems": 2, "maxItems": 5},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=50)
    def test(value):
        rendered = [float(item) for item in value]
        assert len(set(rendered)) == len(rendered), value


def test_canonical_array_unique_items_compares_nested_binary_payloads():
    schema = {
        "type": "array",
        "items": {"type": "array", "items": {"type": "string", "format": "binary"}, "minItems": 1, "maxItems": 1},
        "uniqueItems": True,
        "minItems": 2,
        "maxItems": 3,
    }
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft4Validator)

    @run_given(built, max_examples=10)
    def test(value):
        payloads = [item.data for [item] in value]
        assert len(set(payloads)) == len(payloads) >= 2, value


def test_canonical_string_format_byte():
    built = _canonical_strategy({"type": "string", "format": "byte"}, GenerationConfig(), jsonschema_rs.Draft4Validator)

    @run_given(built, max_examples=25)
    def test(value):
        b64decode(value)


def test_canonical_string_format_binary():
    built = _canonical_strategy(
        {"type": "string", "format": "binary"}, GenerationConfig(), jsonschema_rs.Draft4Validator
    )

    @run_given(built, max_examples=25)
    def test(value):
        assert isinstance(value, Binary), value


@pytest.mark.parametrize("excluded", [{"pattern": "^a"}, {"format": "email"}], ids=["pattern", "format"])
def test_canonical_string_format_binary_with_excluded_text(excluded):
    built = _canonical_strategy(
        {"type": "string", "format": "binary", "not": excluded}, GenerationConfig(), jsonschema_rs.Draft4Validator
    )

    @run_given(built, max_examples=25)
    def test(value):
        assert isinstance(value, Binary), value


BINARY = {"type": "string", "format": "binary"}


@pytest.mark.parametrize(
    ("branches", "is_expected"),
    [
        (
            [{**BINARY, "minLength": 1}, {"type": "string", "format": "uri"}],
            lambda value: isinstance(value, Binary) and len(value.data) >= 1,
        ),
        (
            [
                {"type": "object", "properties": {"file": BINARY}, "required": ["file"]},
                {
                    "type": "object",
                    "properties": {"file": BINARY, "name": {"type": "string"}},
                    "required": ["file", "name"],
                },
            ],
            lambda value: isinstance(value["file"], Binary) and not isinstance(value.get("name"), str),
        ),
    ],
    ids=["text", "object"],
)
def test_canonical_one_of_references_with_binary_format(branches, is_expected):
    definitions = {str(index): branch for index, branch in enumerate(branches)}
    built = _canonical_strategy(
        {"oneOf": [{"$ref": f"#/$defs/{name}"} for name in definitions], "$defs": definitions},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=25)
    def test(value):
        assert is_expected(value), value


def test_canonical_format_drops_values_over_the_length_bound():
    # A format generator ignores length, so the bound is filtered: 32-character date-times must all be discarded.
    schema = {"type": "string", "format": "date-time", "maxLength": 25}
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    @run_given(built, max_examples=25)
    def test(value):
        assert len(value) <= 25, value


def test_canonical_format_drops_values_the_pattern_rejects():
    built = _canonical_strategy(
        {"type": "string", "format": "uuid", "pattern": "^not-a-uuid$"},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    with pytest.raises(Unsatisfiable):
        find_first(built, lambda _: True, max_examples=10)


def test_canonical_object_keeps_declared_names_outside_the_alphabet():
    # The alphabet limits generated strings; a name the schema requires is still generated.
    schema = {"type": "object", "properties": {"é": {"type": "integer"}}, "required": ["é"]}
    built = _canonical_strategy(schema, GenerationConfig(codec="ascii"), jsonschema_rs.Draft202012Validator)

    @run_given(built, max_examples=10)
    def test(value):
        assert "é" in value, value


def test_canonical_pattern_outside_the_alphabet():
    # A pattern containing characters the alphabet excludes still has to draw; the schema wins over the alphabet.
    schema = {"type": "string", "pattern": "^[Ѐ-ӿ]+$"}
    built = _canonical_strategy(schema, GenerationConfig(codec="ascii"), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=10)
    def test(value):
        assert is_valid(value), value


# Bounds where a decimal and its `f64` reading disagree.
NUMERIC_BOUNDS = st.sampled_from(
    [-(10**25), -1, 0, 1, 0.1, 2.5, 1e-7, 10**18 - 1, 1e18, 1e25, 10**25, 1e308, 10**400, 5e-324]
)


MULTIPLE_OF_VALUES = st.sampled_from([1, 2, 7, 0.1, 0.25, 1.5, 1e-7, 1e308])


STRING_PATTERNS = st.sampled_from(["^x", "x$", "^[a-z]{2,4}$", "\\d+", "[0-9]{2}", "^\\w+$", "a|b", "\\s"])


PROPERTY_NAMES = ["a", "b", "ax", "x1", "zz"]


# `^\d` and `^\w+$` read one way in Python and another in the validator's engine.
NAME_CONSTRAINTS = [
    {"enum": ["a", "zz"]},
    {"const": "a"},
    {"pattern": "^x"},
    {"pattern": "^\\d"},
    {"pattern": "^\\w+$"},
    {"maxLength": 3},
]


JSON_VALUES = [None, True, 1, 1.5, "a", "", [], [1], {}, {"a": 1}]


@st.composite
def numeric_schemas(draw):
    schema = {"type": draw(st.sampled_from(["integer", "number"]))}
    keywords = ["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"]
    for keyword in draw(st.sets(st.sampled_from(keywords), max_size=3)):
        schema[keyword] = draw(MULTIPLE_OF_VALUES if keyword == "multipleOf" else NUMERIC_BOUNDS)
    # Canonicalization drops the exclusive bound when its inclusive partner is outside the float range.
    for inclusive, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):
        if abs(schema.get(inclusive, 0)) > sys.float_info.max:
            schema.pop(exclusive, None)
    return schema


@st.composite
def string_schemas(draw):
    schema = {"type": "string"}
    if draw(st.booleans()):
        # A format generator ignores the keywords around it, so the bounds stay loose enough to survive.
        formats = draw(st.lists(st.sampled_from(ASSERTED_FORMATS), min_size=1, max_size=2, unique=True))
        if len(formats) == 1:
            schema["format"] = formats[0]
        else:
            schema["allOf"] = [{"format": name} for name in formats]
        if draw(st.booleans()):
            schema["maxLength"] = draw(st.integers(0, 40))
        if draw(st.booleans()):
            schema["minLength"] = draw(st.integers(0, 8))
        return schema
    if draw(st.booleans()):
        patterns = draw(st.lists(STRING_PATTERNS, min_size=1, max_size=2, unique=True))
        if len(patterns) == 1:
            schema["pattern"] = patterns[0]
        else:
            schema["allOf"] = [{"pattern": pattern} for pattern in patterns]
    if draw(st.booleans()):
        schema["minLength"] = draw(st.integers(0, 4))
    if draw(st.booleans()):
        schema["maxLength"] = draw(st.integers(0, 8))
    return schema


@st.composite
def object_schemas(draw, children):
    schema = {"type": "object"}
    names = sorted(draw(st.sets(st.sampled_from(PROPERTY_NAMES), max_size=3)))
    if names:
        schema["properties"] = {name: draw(children) for name in names}
        schema["required"] = sorted(draw(st.sets(st.sampled_from(names), max_size=2)))
    if draw(st.booleans()):
        schema["additionalProperties"] = draw(st.one_of(st.just(False), children))
    # Two patterns can match one key, and its value has to satisfy both at once.
    patterns = sorted(draw(st.sets(st.sampled_from(["^a", "x$", "^\\d", "^.{2}$"]), max_size=2)))
    if patterns:
        schema["patternProperties"] = {pattern: draw(children) for pattern in patterns}
    if draw(st.booleans()):
        schema["propertyNames"] = draw(st.sampled_from(NAME_CONSTRAINTS))
    if draw(st.booleans()):
        schema["minProperties"] = draw(st.integers(0, 3))
    if draw(st.booleans()):
        schema["maxProperties"] = draw(st.integers(0, 4))
    if len(names) > 1:
        if draw(st.booleans()):
            schema["dependentRequired"] = {names[0]: names[1:]}
        if draw(st.booleans()):
            schema["dependentSchemas"] = {names[0]: {"required": names[1:]}}
    if draw(st.booleans()):
        schema["unevaluatedProperties"] = draw(st.one_of(st.just(False), children))
    return schema


@st.composite
def array_schemas(draw, children):
    schema = {"type": "array"}
    if draw(st.booleans()):
        schema["items"] = draw(st.one_of(st.just(False), children))
    if draw(st.booleans()):
        schema["prefixItems"] = draw(st.lists(children, min_size=1, max_size=2))
    unique = draw(st.booleans())
    if unique:
        schema["uniqueItems"] = True
    if draw(st.booleans()):
        # A `minItems` above the distinct values an element accepts leaves the draw looping on uniqueness.
        schema["minItems"] = draw(st.integers(0, 2 if unique else 3))
    if draw(st.booleans()):
        schema["maxItems"] = draw(st.integers(0, 4))
    if draw(st.booleans()):
        schema["contains"] = draw(children)
        if draw(st.booleans()):
            schema["minContains"] = draw(st.integers(0, 2))
        if draw(st.booleans()):
            schema["maxContains"] = draw(st.integers(1, 3))
    if draw(st.booleans()):
        schema["unevaluatedItems"] = draw(st.one_of(st.just(False), children))
    return schema


@st.composite
def pointer_schemas(draw, children):
    # Only sound at the document root: a nested copy would place its target where `#` cannot reach it.
    target = draw(children)
    if draw(st.booleans()):
        return {"$defs": {"target": target}, "$ref": "#/$defs/target"}
    if draw(st.booleans()):
        return {"$defs": {"target": {"$anchor": "target", **target}}, "$ref": "#target"}
    return {"$defs": {"target": {"$dynamicAnchor": "target", **target}}, "$dynamicRef": "#target"}


ANY_SCHEMA = st.recursive(
    st.one_of(
        st.sampled_from([{}, {"type": "null"}, {"type": "boolean"}]),
        numeric_schemas(),
        string_schemas(),
        st.builds(lambda value: {"const": value}, st.sampled_from(JSON_VALUES)),
        st.builds(
            lambda values: {"enum": values},
            st.lists(st.sampled_from(JSON_VALUES), min_size=1, max_size=4, unique_by=repr),
        ),
    ),
    lambda children: st.one_of(
        object_schemas(children),
        array_schemas(children),
        st.builds(lambda branches: {"anyOf": branches}, st.lists(children, min_size=1, max_size=3)),
        st.builds(lambda branches: {"allOf": branches}, st.lists(children, min_size=2, max_size=2)),
    ),
    max_leaves=4,
)


def assert_generation_is_sound(
    schemas, *, max_examples, min_validated, validator_cls=jsonschema_rs.Draft202012Validator, allow_unbuildable=False
):
    validated = 0

    @run_given(schema=schemas, data=st.data(), max_examples=max_examples)
    def test(schema, data):
        nonlocal validated
        try:
            built = _canonical_strategy(schema, GenerationConfig(), validator_cls)
        except InvalidSchema:
            # A schema left with no values to draw has nothing to check for soundness.
            assume(False)
        try:
            value = data.draw(built)
            is_valid = validator_cls(
                schema, validate_formats=True, pattern_options=FANCY_REGEX_OPTIONS, offline=True
            ).is_valid
        except InvalidArgument:
            # Hypothesis rejects a collection minimum size past its own buffer, whatever builds the strategy.
            if not allow_unbuildable:
                raise
            assume(False)
        except jsonschema_rs.ValidationError:
            # Nothing can say whether a value fits a schema the validator itself refuses to load.
            if not allow_unbuildable:
                raise
            assume(False)
        assert is_valid(value), (schema, value)
        validated += 1

    # Schemas that never reach the assertion would leave the run green and empty.
    assert validated > min_validated, validated


def test_canonical_generation_soundness():
    # Unsound shapes are rare among random schemas, so the sweep needs breadth.
    assert_generation_is_sound(ANY_SCHEMA, max_examples=300, min_validated=50)


def test_canonical_number_generation_soundness():
    # Unsound shapes are rare among random schemas, so the sweep needs breadth.
    assert_generation_is_sound(numeric_schemas(), max_examples=500, min_validated=100)


def test_canonical_string_generation_soundness():
    # Unsound shapes are rare among random schemas, so the sweep needs breadth.
    assert_generation_is_sound(string_schemas(), max_examples=500, min_validated=100)


@st.composite
def content_string_schemas(draw):
    schema = {"type": "string"}
    if draw(st.booleans()):
        schema["contentEncoding"] = draw(st.sampled_from(["base64", "quoted-printable"]))
    if draw(st.booleans()):
        schema["contentMediaType"] = draw(st.sampled_from(["application/json", "text/plain"]))
    if draw(st.booleans()):
        # Loose enough that an encoded value still has a chance of matching.
        schema["pattern"] = draw(st.sampled_from(["^.", "[a-zA-Z]", "^[!-~]*$", "="]))
    if draw(st.booleans()):
        schema["minLength"] = draw(st.integers(0, 4))
    if draw(st.booleans()):
        schema["maxLength"] = draw(st.integers(0, 20))
    return schema


def test_canonical_content_generation_soundness():
    # Unsound shapes are rare among random schemas, so the sweep needs breadth.
    assert_generation_is_sound(
        content_string_schemas(), max_examples=300, min_validated=50, validator_cls=jsonschema_rs.Draft7Validator
    )


def test_canonical_object_generation_soundness():
    # Unsound shapes are rare among random schemas, so the sweep needs breadth.
    assert_generation_is_sound(object_schemas(ANY_SCHEMA), max_examples=400, min_validated=50)


def test_canonical_array_generation_soundness():
    # Unsound shapes are rare among random schemas, so the sweep needs breadth.
    assert_generation_is_sound(array_schemas(ANY_SCHEMA), max_examples=300, min_validated=50)


def test_canonical_pointer_generation_soundness():
    # Unsound shapes are rare among random schemas, so the sweep needs breadth.
    assert_generation_is_sound(pointer_schemas(ANY_SCHEMA), max_examples=300, min_validated=50)


METASCHEMAS = [
    (jsonschema_rs.Draft4Validator, {"$ref": "http://json-schema.org/draft-04/schema#"}),
    (jsonschema_rs.Draft6Validator, {"$ref": "http://json-schema.org/draft-06/schema#"}),
    (jsonschema_rs.Draft7Validator, {"$ref": "http://json-schema.org/draft-07/schema#"}),
    (jsonschema_rs.Draft201909Validator, {"$ref": "https://json-schema.org/draft/2019-09/schema"}),
    (jsonschema_rs.Draft202012Validator, {"$ref": "https://json-schema.org/draft/2020-12/schema"}),
]


METASCHEMA_IDS = ["draft4", "draft6", "draft7", "draft2019-09", "draft2020-12"]


@pytest.mark.parametrize(("validator_cls", "metaschema"), METASCHEMAS, ids=METASCHEMA_IDS)
@pytest.mark.filterwarnings("error::hypothesis.errors.HypothesisWarning")
def test_metaschema_generation(validator_cls, metaschema):
    built = _canonical_strategy(metaschema, GenerationConfig(), validator_cls)
    is_valid = validator_cls(metaschema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value


@pytest.mark.parametrize(("validator_cls", "metaschema"), METASCHEMAS, ids=METASCHEMA_IDS)
@pytest.mark.filterwarnings("error::hypothesis.errors.HypothesisWarning")
def test_metaschema_generation_soundness(validator_cls, metaschema):
    schemas = _canonical_strategy(metaschema, GenerationConfig(), validator_cls)
    assert schemas is not None
    # 250: metaschema draws are mostly shallow, so a smaller budget makes the 50-validation minimum flaky.
    # A metaschema accepts bounds no draw can satisfy, like `minItems` past what a single draw holds.
    assert_generation_is_sound(
        schemas, max_examples=250, min_validated=50, validator_cls=validator_cls, allow_unbuildable=True
    )


def test_every_alternative_declining_reports_the_reason():
    # The `anyOf` has nothing left to draw from, and the pattern is what the user has to change.
    schema = {
        "anyOf": [
            {"type": "string", "pattern": r"\p{Tibetan}"},
            {"type": "string", "pattern": r"\p{Thaana}"},
        ]
    }

    with pytest.raises(UnsupportedRegexPattern, match=r"Tibetan|Thaana"):
        _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)


def test_array_with_undrawable_items_and_no_min_items_is_empty():
    # No value fills a position, but an array that needs none of them is still a value.
    schema = {"type": "array", "items": {"type": "string", "pattern": r"\p{Tibetan}"}}

    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    @run_given(built, max_examples=5)
    def test(value):
        assert value == []


def test_array_with_undrawable_items_and_min_items_declines():
    schema = {"type": "array", "items": {"type": "string", "pattern": r"\p{Tibetan}"}, "minItems": 1}

    with pytest.raises(UnsupportedRegexPattern, match="Tibetan"):
        _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)


# Items must be a boolean and an array at once, so the only valid array is `[]`.
UNDRAWABLE_RECURSIVE_ITEMS = {"allOf": [{"type": "boolean"}, {"$ref": "#/$defs/item"}]}


@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "additionalProperties": {"$ref": "#/$defs/item"},
            "$defs": {"item": {"type": "array", "items": UNDRAWABLE_RECURSIVE_ITEMS, "maxItems": 1}},
        },
        {
            "type": "array",
            "items": {"$ref": "#/$defs/item"},
            "maxItems": 2,
            "$defs": {"item": {"type": "array", "items": UNDRAWABLE_RECURSIVE_ITEMS, "maxItems": 1}},
        },
        {
            "type": "object",
            "additionalProperties": {"$ref": "#/$defs/item"},
            "$defs": {
                "item": {"type": "array", "items": UNDRAWABLE_RECURSIVE_ITEMS, "maxItems": 1, "uniqueItems": True}
            },
        },
        {
            "type": "object",
            "additionalProperties": {"$ref": "#/$defs/item"},
            "$defs": {
                "item": {
                    "type": "array",
                    "prefixItems": [{"type": "integer"}],
                    "items": UNDRAWABLE_RECURSIVE_ITEMS,
                    "maxItems": 2,
                }
            },
        },
    ],
    ids=["additional-properties", "items", "unique-items", "prefix-items"],
)
def test_recursive_array_with_undrawable_items_is_drawn_without_them(schema):
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
    is_valid = jsonschema_rs.Draft202012Validator(schema).is_valid

    @run_given(built, max_examples=25)
    def test(value):
        assert is_valid(value), value

    find(built, lambda value: len(value) > 0, settings=settings(max_examples=1000, database=None))


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "items": {"type": "string"}, "contains": {"pattern": "(?<=a+)b"}, "minItems": 2},
        {
            "type": "array",
            "items": {"type": "string"},
            "contains": {"pattern": "(?<=a+)b"},
            "maxContains": 1,
            "minItems": 2,
        },
    ],
    ids=["minItems", "maxContains"],
)
def test_array_with_undrawable_contains_pattern_declines(schema):
    # `contains` requires characters no draw can produce, so the array is undrawable rather than filtered forever.
    with pytest.raises(UnsupportedRegexPattern, match=r"\(\?<=a\+\)b"):
        _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)
