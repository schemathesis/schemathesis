from __future__ import annotations

import json
import re
import sys
from math import inf, nextafter
from unittest.mock import ANY

import hypothesis.strategies as st
import jsonschema_rs
import pytest
from hypothesis import given, settings
from hypothesis.errors import Unsatisfiable

from schemathesis.core.cache import MISSING
from schemathesis.core.jsonschema import BUNDLE_STORAGE_KEY, make_validator_for
from schemathesis.core.jsonschema.patterns import update_quantifier
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import deepclone, transform
from schemathesis.generation import GenerationMode
from schemathesis.generation.coverage import MAX_PINNED_REGISTRIES, GenerationSession
from schemathesis.openapi.generation.filters import is_invalid_path_parameter
from schemathesis.specs.openapi.converter import to_json_schema
from schemathesis.specs.openapi.coverage import _schema
from schemathesis.specs.openapi.coverage._schema import (
    MAX_DRAWN_ARRAY_ITEMS,
    OVERSIZED_STRING_LENGTH,
    CoverageContext,
    CoverageScenario,
    CoverageValue,
    _negative_format,
    _positive_number,
    _positive_string,
    cover_schema_iter,
)
from test.specs.openapi.coverage.helpers import scenario_values
from test.utils import to_float32

OVERSIZED = "a" * OVERSIZED_STRING_LENGTH
SPLIT_UUID_PATTERN = r"^([0-9a-f]{10}-|)[A-Fa-f0-9]{8}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{12}$"
UUID_PATTERN = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

PATTERN = "^\\d+$"


def cover_schema(ctx: CoverageContext, schema: dict) -> list:
    return [value.value for value in cover_schema_iter(ctx, schema)]


def assert_unique(values: list):
    seen = set()
    for value in values:
        if isinstance(value, CoverageValue):
            value = value.value
        if isinstance(value, ((dict, list))):
            try:
                serialized = jsonschema_rs.canonical.json.to_string(value)
            except ValueError:
                serialized = json.dumps(value, sort_keys=True)
            key = (type(value), serialized)
        else:
            key = (type(value), value)
        assert key not in seen
        seen.add(key)


def assert_conform(values: list, schema: dict):
    try:
        validator = jsonschema_rs.Draft7Validator(schema, validate_formats=True)
    except jsonschema_rs.ValidationError:
        # Schema itself is invalid (e.g., pattern: 0.0), skip validation
        return
    for value in values:
        if isinstance(value, CoverageValue):
            value = value.value
        validator.validate(value)


def assert_covered_values_conform(ctx, schema: dict):
    values = cover_schema(ctx, schema)
    assert values
    assert_conform(values, schema)


def assert_not_conform(values: list, schema: dict):
    if isinstance(schema, dict) and schema.get("format") == "unknown":
        # Can't validate the format
        return
    try:
        validator = jsonschema_rs.Draft7Validator(schema, validate_formats=True)
    except jsonschema_rs.ValidationError:
        # Schema itself is invalid (e.g., pattern: 0.0), skip validation
        return
    for entry in values:
        try:
            validator.validate(entry)
            raise AssertionError(f"Value {entry} conforms to {schema}")
        except (jsonschema_rs.ValidationError, ValueError):
            pass


def assert_covers(ctx: CoverageContext, schema: dict, expected: list):
    covered = cover_schema(ctx, schema)
    assert covered == expected
    assert_unique(covered)
    assert_conform(covered, schema)


def assert_covers_negative(ctx: CoverageContext, schema: dict, expected: list):
    covered = cover_schema(ctx, schema)
    assert covered == expected
    assert_unique(covered)
    assert_not_conform(covered, schema)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (True, [None, True, False, "", 0, 2**63, [None, None], {}]),
        ({"type": "null"}, [None]),
        ({"const": 42}, [42]),
        ({"not": {"type": "null"}}, [0, 0.5, "true", "AAA"]),
    ],
)
def test_positive_primitive_schemas(positive_ctx, schema, expected):
    assert_covers(positive_ctx, schema, expected)


class AnyString:
    def __eq__(self, value: object, /) -> bool:
        return isinstance(value, str)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (False, [None, True, False, "", 0, 2**63, [None, None], {}]),
        ({"type": "null"}, [0, 0.5, "true", "AAA"]),
        # Canonicalization drops `type` beside `enum`; type violations come from the values, and the two "AAA" dedupe.
        ({"enum": [1, 2]}, ["AAA", 0.5, "true", "null", ["null", "null"]]),
        # Enum entries outside the declared type are negatives; integers fit `number`, "true" reads as a boolean.
        (
            {"type": "number", "enum": [2.5, 1, "a", True]},
            ["true", "null", "AAA", ["null", "null"], "", -58800, "a", True],
        ),
        ({"type": "boolean", "enum": ["true", True, "x"]}, [2, 0.5, "null", "AAA", ["null", "null"], -58800, "x"]),
        ({"multipleOf": 2}, lambda x: x % 2 != 0),
        # Unknown formats have no validation semantics, so no negative cases can be generated
        ({"format": "unknown"}, []),
        ({"uniqueItems": True}, [["null", "null"]]),
        ({"exclusiveMinimum": 5}, [5]),
        ({"exclusiveMaximum": 5}, [5]),
        ({"minimum": 5, "exclusiveMinimum": True}, [5]),
        ({"maximum": 10, "exclusiveMaximum": True}, [10]),
        ({"not": {"type": "null"}}, []),
    ],
)
def test_negative_primitive_schemas(negative_ctx, schema, expected):
    covered = cover_schema(negative_ctx, schema)
    if callable(expected):
        assert len(covered) == 1
        assert expected(covered[0])
    else:
        assert covered == expected
    assert_unique(covered)
    assert_not_conform(covered, schema)


@pytest.mark.parametrize(
    ("media_type", "schema", "expected"),
    [
        (
            None,
            {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer", "nullable": True}}},
            [
                0,
                False,
                None,
                "AAA",
                [None, None],
                *({"a": value, "b": 0} for value in (2.5890419884777833e-42, False, None, "AAA", [None, None], {})),
                *({"a": 0, "b": value} for value in (2.5890419884777833e-42, False, "AAA", [None, None], {})),
            ],
        ),
        (("application", "octet-stream"), {"type": "string"}, [0, False, None, [None, None], {}]),
        (("application", "json"), {"type": "string", "format": "binary"}, [0, False, None, [None, None], {}]),
    ],
    ids=["nullable-sibling", "octet-string", "json-binary"],
)
def test_negative_type_body_values(ctx_factory, media_type, schema, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY, media_type=media_type, generation_modes=[GenerationMode.NEGATIVE]
    )
    assert scenario_values(ctx, schema, CoverageScenario.INCORRECT_TYPE) == expected


# Form and XML bodies send property values as text; a negative value whose text is still valid is dropped.
@pytest.mark.parametrize(
    ("media_type", "expected"),
    [
        (
            ("application", "xml"),
            [
                0,
                0.5,
                True,
                [None, None],
                {"a": 0, "b": 0.0},
                {"a": None, "b": 0.0},
                {"a": "0", "b": 0.0},
                *({"a": "00", "b": value} for value in (True, None, "AAA", [None, None], {}, 6)),
                {"b": 0.0},
                {"a": "00"},
            ],
        ),
        (
            ("application", "x-www-form-urlencoded"),
            [{"a": "0", "b": 0.0}, *({"a": "00", "b": value} for value in (True, "AAA", 6)), {"b": 0.0}, {"a": "00"}],
        ),
    ],
    ids=["xml", "urlencoded"],
)
def test_negative_properties_for_text_bodies(ctx_factory, media_type, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY, media_type=media_type, generation_modes=[GenerationMode.NEGATIVE]
    )
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string", "minLength": 2}, "b": {"type": "number", "maximum": 5}},
        "required": ["a", "b"],
    }
    assert cover_schema(ctx, schema) == expected


def test_negative_const(ctx_factory):
    # `const` arrived in Draft 6; only dialects whose validator enforces it get the negation.
    negative_ctx = ctx_factory(
        generation_modes=[GenerationMode.NEGATIVE], validator_cls=jsonschema_rs.Draft202012Validator
    )
    assert_covers_negative(negative_ctx, {"const": 42}, ["AAA", 0.5, "true", "null", ["null", "null"]])


# Draft 6 and later read whole floats like `1.0` as integers; Draft 4 does not.
@pytest.mark.parametrize(
    ("schema", "validator_cls", "expected"),
    [
        ({"type": "integer", "enum": [1.0, 2]}, jsonschema_rs.Draft4Validator, [1.0]),
        ({"type": "integer", "const": 3.0}, jsonschema_rs.Draft202012Validator, []),
        ({"type": "string", "enum": ["a", 1.0]}, jsonschema_rs.Draft202012Validator, [1.0]),
    ],
    ids=["enum-draft4", "const-draft2020-12", "string-draft2020-12"],
)
def test_negative_enum_entries_of_the_declared_type_are_not_type_mismatches(
    ctx_factory, schema, validator_cls, expected
):
    negative_ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE], validator_cls=validator_cls)
    assert [
        value.value
        for value in cover_schema_iter(negative_ctx, schema)
        if value.description == "Enum value with type mismatching the declared 'type'"
    ] == expected


def test_positive_null_default_or_example_round_trips(positive_ctx):
    covered = cover_schema(positive_ctx, {"type": ["string", "null"], "default": None})
    assert None in covered, f"`null` default/example was dropped: {covered!r}"


def test_unbounded_array_positive_baseline_is_non_empty(positive_ctx):
    # An empty list never exercises items-level keywords on the wire; coverage must emit a populated baseline first.
    covered = cover_schema(positive_ctx, {"type": "array", "items": {"type": "integer", "format": "int32"}})
    assert covered
    assert covered[0], covered


@given(value=st.dictionaries(st.text(), st.text() | st.integers() | st.booleans() | st.none(), max_size=5))
@settings(max_examples=50)
def test_dicts_always_invalid_as_path_parameters(value):
    # dict.__repr__ always contains `{` and `}`, making all dicts invalid path parameters.
    assert is_invalid_path_parameter(value)


def test_negative_type_string_for_integer_is_non_empty(ctx_factory):
    location = ParameterLocation.QUERY
    # A blank value may read as absent, so the string-type negative must contain text of its own.
    ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE], location=location)
    values = cover_schema(ctx, {"type": "integer", "format": "int32"})
    assert "AAA" in values, f"{location}: no non-empty string-type negative; got {values!r}"


@pytest.mark.parametrize("allow_extra_parameters", [True, False])
def test_unexpected_parameters_control(ctx_factory, allow_extra_parameters):
    schema = {
        "type": "object",
        "properties": {"token": {"type": "string"}},
        "required": ["token"],
        "additionalProperties": False,
    }
    ctx = ctx_factory(
        location=ParameterLocation.QUERY,
        generation_modes=[GenerationMode.NEGATIVE],
        allow_extra_parameters=allow_extra_parameters,
    )
    scenarios = {value.scenario for value in cover_schema_iter(ctx, schema)}
    if allow_extra_parameters:
        assert CoverageScenario.OBJECT_UNEXPECTED_PROPERTIES in scenarios
    else:
        assert CoverageScenario.OBJECT_UNEXPECTED_PROPERTIES not in scenarios


@pytest.mark.parametrize(
    ("schema", "lengths"),
    [
        ({"type": "string"}, {0}),
        ({"type": "string", "example": "test"}, {4}),
        ({"type": "string", "example": "test", "default": "test"}, {4}),
        ({"type": "string", "minLength": 0}, {0}),
        ({"type": "string", "minLength": 5, "maxLength": 5}, {5}),
        ({"type": "string", "minLength": 0, "maxLength": 512, "pattern": r"^[\w\W]+$"}, {1}),
        # A nullable string's union type must not let generation pick null and skip both length variants.
        ({"type": ["string", "null"], "maxLength": 10}, {9, 10}),
        # Falsy `default`/`example` are still set: empty string must be exercised.
        ({"type": "string", "default": ""}, {0}),
    ],
)
def test_positive_string(ctx_factory, schema, lengths):
    covered = list(_positive_string(ctx_factory(), schema))
    assert_unique(covered)
    for length in lengths:
        assert len([x for x in covered if isinstance(x.value, str) and len(x.value) == length]) == 1
    for value in covered:
        assert isinstance(value.value, str), f"non-string from _positive_string: {value.value!r}"
    assert_conform(covered, schema)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        # Too permissive: every value is stringified anyway.
        ({"type": "string"}, []),
        ({"type": "string", "minLength": 5}, [0, 0.5, "true", "null", ["null", "null"], "0000"]),
        (
            {"type": "string", "minLength": 5, "maxLength": 10},
            [0, 0.5, "true", "null", ["null", "null"], "0000", "00000000000"],
        ),
        (
            {"type": "string", "maxLength": 3, "enum": ["abc", "ab"]},
            [0, 0.5, "true", "null", ["null", "null"], "0000", "AAA"],
        ),
        ({"type": "string", "maxLength": 3, "const": "abc"}, ["true", "null", ["null", "null"], "0000"]),
        ({"type": "integer", "maxLength": 3}, [0.5, "true", "null", "AAA", ["null", "null"], ""]),
        ({"type": "string", "pattern": "^a+$", "maxLength": 0}, [0, 0.5, "true", "null", ["null", "null"], "", "a"]),
    ],
)
def test_negative_string(negative_ctx, schema, expected):
    assert_covers_negative(negative_ctx, schema, expected)


def test_negative_string_with_pattern(negative_ctx):
    schema = {
        "type": "string",
        "minLength": 5,
        "maxLength": 8,
        "pattern": r"^[\da-z]+$",
    }
    assert_covers_negative(
        negative_ctx, schema, [0, 0.5, "true", "null", ["null", "null"], "0000", "000000000", AnyString()]
    )


def test_negative_maxitems_when_unique_items_exhaust_enum(negative_ctx):
    # No longer unique array exists, yet servers may check length first, so the maxItems negative repeats enum values.
    schema = {
        "type": "array",
        "uniqueItems": True,
        "minItems": 1,
        "maxItems": 11,
        "items": {"type": "string", "enum": ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k"]},
    }
    above_max = scenario_values(negative_ctx, schema, CoverageScenario.ARRAY_ABOVE_MAX_ITEMS)
    assert above_max, "Expected an above-maxItems negative case"
    assert all(len(v) == 12 for v in above_max)
    assert all(item in schema["items"]["enum"] for v in above_max for item in v)


@pytest.mark.parametrize(
    "items",
    [
        {"type": "string"},
        {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}},
        {"type": "array", "maxItems": 100, "items": {"type": "string"}},
    ],
    ids=["strings", "objects", "nested-arrays"],
)
def test_negative_maxitems_sends_one_oversized_string(ctx_factory, items):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    schema = {"type": "array", "maxItems": 4000, "items": items}
    [value] = [
        value for value in scenario_values(ctx, schema, CoverageScenario.ARRAY_ABOVE_MAX_ITEMS) if len(value) == 4001
    ]
    copies = json.dumps(value).count(OVERSIZED)
    assert copies == 1


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "array", "maxItems": 2, "uniqueItems": True, "items": {"type": "integer"}}, [0, 1, -1]),
        ({"type": "array", "maxItems": 2, "contains": {"const": 7}}, [7, None, None]),
        (
            {"type": "array", "maxItems": 2, "prefixItems": [{"const": "a"}], "items": {"type": "integer"}},
            ["a", 0, 0],
        ),
    ],
    ids=["unique", "contains", "prefix-items"],
)
def test_negative_max_items_values(ctx_factory, schema, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert scenario_values(ctx, schema, CoverageScenario.ARRAY_ABOVE_MAX_ITEMS) == [expected]


def test_negative_min_items_does_not_blank_the_path_segment(ctx_factory):
    ctx = ctx_factory(location=ParameterLocation.PATH, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, {"type": "array", "minItems": 1}, CoverageScenario.ARRAY_BELOW_MIN_ITEMS) == []


def test_negative_pattern_for_header_with_permissive_pattern(ctx_factory):
    # `^[A-Z0-9_]*$` accepts the empty string, yet a header-safe value violating it must still be found.
    ctx = ctx_factory(location=ParameterLocation.HEADER, generation_modes=[GenerationMode.NEGATIVE])
    schema = {"type": "string", "pattern": "^[A-Z0-9_]*$"}
    out = scenario_values(ctx, schema, CoverageScenario.INVALID_PATTERN)
    assert out, "Expected at least one pattern-violation negative for header parameter"
    compiled = re.compile(schema["pattern"])
    for value in out:
        assert isinstance(value, str)
        assert not compiled.fullmatch(value), f"Value {value!r} matches the pattern"


def test_negative_maxlength_emitted_with_unsatisfiable_pattern(negative_ctx):
    # An unsatisfiable `pattern` must not block the maxLength violation, even if the string also breaks the pattern.
    schema = {"type": "string", "maxLength": 90, "minLength": 1, "pattern": r" ^[-\w\._\(\)]+[^\.]$"}
    above_max = scenario_values(negative_ctx, schema, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    assert above_max, "Expected an above-maxLength negative case"
    assert all(len(s) == 91 for s in above_max)


@pytest.mark.parametrize(
    ("location", "schema", "scenario", "expected"),
    [
        (
            ParameterLocation.QUERY,
            {"type": ["boolean", "string"], "maxLength": 0},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["A"],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["boolean", "string"], "maxLength": 0, "pattern": "^[01]$"},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            [],
        ),
        (
            ParameterLocation.QUERY,
            {"maxLength": 3},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["AAAA"],
        ),
        (
            ParameterLocation.HEADER,
            {"type": ["string", "null"], "minLength": 1},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            [],
        ),
    ],
    ids=[
        "query-boolean-max-length",
        "query-boolean-only-boolean-texts",
        "query-untyped-max-length",
        "header-nullable-blank",
    ],
)
def test_length_violations_avoid_text_read_as_another_type(ctx_factory, location, schema, scenario, expected):
    # `0` or a blank text breaks a string length limit, yet a server reads it as `false`, `0` or null, all valid.
    ctx = ctx_factory(location=location, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, schema, scenario) == expected


@pytest.mark.parametrize(
    ("location", "schema", "scenario", "expected"),
    [
        (
            ParameterLocation.QUERY,
            {"type": ["boolean", "string"], "pattern": "^[a-zA-Z0-9_-]+$", "format": "email"},
            CoverageScenario.INVALID_FORMAT,
            ["A"],
        ),
        (
            ParameterLocation.PATH,
            {"type": ["integer", "string"], "format": "date"},
            CoverageScenario.INVALID_FORMAT,
            ["A"],
        ),
        (
            ParameterLocation.HEADER,
            {"type": ["number", "string"], "pattern": "^[a-z]+$", "minLength": 2},
            CoverageScenario.INVALID_PATTERN,
            ["AA"],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["integer", "string"], "pattern": "^[0-9]+$", "format": "date"},
            CoverageScenario.INVALID_FORMAT,
            [],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["integer", "string"], "pattern": "^\\D$", "minLength": 1, "maxLength": 1},
            CoverageScenario.INVALID_PATTERN,
            [],
        ),
    ],
    ids=[
        "query-boolean-format",
        "path-integer-format",
        "header-number-pattern",
        "query-integer-format-only-digits",
        "query-integer-pattern-only-digits",
    ],
)
def test_format_and_pattern_violations_avoid_text_read_as_another_declared_type(
    ctx_factory, location, schema, scenario, expected
):
    # `0` breaks `format` or `pattern` as a string, yet a server reads it as `false` or `0`, both valid.
    ctx = ctx_factory(location=location, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, schema, scenario) == expected


def test_not_negatives_avoid_text_read_as_valid(ctx_factory):
    # `null` or `true` are sent as the text "null" or "true", a valid string.
    ctx = ctx_factory(location=ParameterLocation.QUERY, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, {"type": "string", "not": {"type": "null"}}, CoverageScenario.MATCHES_NOT_SCHEMA) == []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "format": "email", "minLength": 6},
        {"type": "string", "format": "uuid", "minLength": 50},
    ],
    ids=["email", "uuid"],
)
def test_negative_minlength_emitted_with_constraining_format(negative_ctx, schema):
    # No valid email of length 5; the minLength violation must still be emitted.
    below_min = scenario_values(negative_ctx, schema, CoverageScenario.STRING_BELOW_MIN_LENGTH)
    assert below_min, "Expected a below-minLength negative case"
    assert all(isinstance(s, str) and len(s) == schema["minLength"] - 1 for s in below_min)


def test_negative_maxlength_emitted_with_constraining_format_large_limit(negative_ctx):
    # unknown format can't produce a 2001-char string; the violation must still be emitted.
    schema = {"type": "string", "format": "duration", "maxLength": 2000, "minLength": 1}
    above_max = scenario_values(negative_ctx, schema, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    assert above_max, "Expected an above-maxLength negative case"
    assert all(isinstance(s, str) and len(s) == 2001 for s in above_max)


def test_negative_maxlength_above_buffer(negative_ctx):
    max_length = 65536
    schema = {"type": "string", "maxLength": max_length}
    above_max = scenario_values(negative_ctx, schema, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    assert len(above_max) == 1
    assert len(above_max[0]) == max_length + 1


@pytest.mark.parametrize("multiple_of", [None, 2])
@pytest.mark.parametrize(
    ("schema", "values", "with_multiple_of"),
    [
        ({"type": "integer"}, [0, 2**63], [0, 2**63]),
        ({"type": "integer", "example": 2, "default": 4}, [2, 4, 2**63], [2, 4, 2**63]),
        # Falsy `default` alongside truthy `examples`: both must be emitted.
        ({"type": "integer", "default": 0, "examples": [1]}, [1, 0, 2**63], [0, 2**63]),
        # A `default` equal to `example` stays deduplicated when `examples` are also declared.
        ({"type": "number", "example": 1, "examples": [2], "default": 1.0}, [1, 2, 2**63], [2, 2**63]),
        ({"type": "number", "minimum": 5.5}, [5.5, 6.5, 2**63], [6, 8, 2**63]),
        (
            {"type": "number", "minimum": 0, "exclusiveMinimum": True, "maximum": 1, "exclusiveMaximum": True},
            [nextafter(0.0, inf), nextafter(1.0, -inf)],
            [],
        ),
        ({"type": "integer", "exclusiveMaximum": 10}, [9, 8], [8, 6]),
        ({"type": "integer", "exclusiveMinimum": 5, "exclusiveMaximum": 10}, [6, 7, 9, 8], [6, 8]),
    ],
)
def test_positive_number(ctx_factory, schema, multiple_of, values, with_multiple_of):
    if with_multiple_of is None and multiple_of is not None:
        pytest.skip("This test is not applicable for multiple_of=None")
    if multiple_of is not None:
        schema = {**schema, "multipleOf": multiple_of}
        values = with_multiple_of
    covered = [value.value for value in _positive_number(ctx_factory(), schema)]
    assert_unique(covered)
    assert covered == values
    assert_conform(covered, schema)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "object"}, [{}]),
        ({"type": "object", "example": {"A": 42}}, [{"A": 42}]),
        ({"type": "object", "example": {"A": 42}, "default": {"A": 42}}, [{"A": 42}]),
        ({"type": "object", "example": {"A": 42}, "default": {"A": 43}}, [{"A": 42}, {"A": 43}]),
        (
            {
                "type": "object",
                "properties": {"foo": True},
                "required": ["foo"],
            },
            [
                {"foo": ANY},
                {"foo": ANY},
                {"foo": ANY},
                {"foo": ANY},
                {"foo": ANY},
                {"foo": 2**63},
                {"foo": ANY},
                {"foo": ANY},
            ],
        ),
        (
            {
                "type": "object",
                "properties": {"foo": {"type": "integer", "example": 42}},
                "required": ["foo"],
            },
            [
                {"foo": 42},
                {"foo": 2**63},
            ],
        ),
        # A nested object with only `properties` lifts each property example into the template.
        (
            {
                "type": "object",
                "properties": {
                    "settings": {"properties": {"active": {"type": "boolean", "example": True}}},
                },
                "required": ["settings"],
            },
            [
                {"settings": {"active": True}},
                {"settings": {}},
                {"settings": {"active": False}},
            ],
        ),
        (
            {
                "type": "object",
                "required": ["foo"],
                "properties": {
                    "foo": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["bar"],
                            "properties": {
                                "bar": {
                                    "allOf": [
                                        {
                                            "type": "string",
                                        },
                                        {
                                            "minLength": 1,
                                            "maxLength": 100,
                                        },
                                    ]
                                },
                            },
                        },
                    }
                },
            },
            [
                {"foo": []},
                {
                    "foo": [
                        {
                            "bar": "0",
                        },
                    ],
                },
                {
                    "foo": [
                        {
                            "bar": "00",
                        },
                    ],
                },
                {
                    "foo": [
                        {
                            "bar": "0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
                        },
                    ],
                },
                {
                    "foo": [
                        {
                            "bar": "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
                        },
                    ],
                },
            ],
        ),
        # 3 properties, 2 required
        (
            {
                "type": "object",
                "properties": {
                    "req1": {"type": "string"},
                    "req2": {"type": "integer"},
                    "opt1": {"type": "string"},
                },
                "required": ["req1", "req2"],
            },
            [
                {"req1": "", "req2": 0, "opt1": ""},
                {"req1": "", "req2": 0},
                {"req1": "", "req2": 2**63, "opt1": ""},
            ],
        ),
        # 6 properties, 2 required
        (
            {
                "type": "object",
                "properties": {
                    "req1": {"type": "string"},
                    "req2": {"type": "integer"},
                    "opt1": {"type": "string"},
                    "opt2": {"type": "number"},
                    "opt3": {"type": "array"},
                    "opt4": {"type": "boolean"},
                },
                "required": ["req1", "req2"],
            },
            [
                {"req1": "", "req2": 0, "opt1": "", "opt2": 0.0, "opt3": [None, None], "opt4": False},
                {"req1": "", "req2": 0, "opt1": ""},
                {"req1": "", "req2": 0, "opt2": 0.0},
                {"req1": "", "req2": 0, "opt3": [None, None]},
                {"req1": "", "req2": 0, "opt4": False},
                {"req1": "", "req2": 0, "opt1": "", "opt2": 0.0},
                {"req1": "", "req2": 0, "opt1": "", "opt2": 0.0, "opt3": [None, None]},
                {"req1": "", "req2": 0},
                {"req1": "", "req2": 2**63, "opt1": "", "opt2": 0, "opt3": [None, None], "opt4": False},
                {"req1": "", "req2": 0, "opt1": "", "opt2": 2**63, "opt3": [None, None], "opt4": False},
                {"opt1": "", "opt2": 0.0, "opt3": [None, None], "opt4": True, "req1": "", "req2": 0},
            ],
        ),
        # Multi-branch items need one array per branch; boundary-size arrays repeat a single branch.
        (
            {
                "type": "array",
                "maxItems": 3,
                "items": {
                    "anyOf": [
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["a"],
                            "properties": {"a": {"type": "string"}},
                        },
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["b"],
                            "properties": {"b": {"type": "string"}},
                        },
                    ],
                },
            },
            [
                [{"a": ""}],
                [],
                [{"a": ""}, {"a": ""}, {"a": ""}],
                [{"a": ""}, {"a": ""}],
                [{"b": ""}],
            ],
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "example": [1, 2, 3], "default": [4, 5, 6]},
            [
                [1, 2, 3],
                [4, 5, 6],
                [0],
                [2**63],
            ],
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 5},
            [
                [0, 0],
                [0, 0, 0],
                [0, 0, 0, 0, 0],
                [0, 0, 0, 0],
            ],
        ),
        # Unsatisfiable allOf - invalid pattern type
        (
            {
                "allOf": [
                    {"type": "string", "pattern": 0.0},
                    {"maxLength": 160},
                ]
            },
            [],
        ),
    ],
)
def test_positive_other(positive_ctx, schema, expected):
    assert_covers(positive_ctx, schema, expected)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            # These are query parameters and strings are not possible to negate
            {
                "properties": {
                    "foo": {"type": "string"},
                    "bar": {"type": "string"},
                },
                "required": ["foo", "bar"],
            },
            [
                {
                    "bar": "",
                },
                {
                    "foo": "",
                },
            ],
        ),
        (
            {
                "properties": {
                    "foo": {"type": "string", "maxLength": 3},
                    "bar": {"type": "string", "maxLength": 3},
                },
                "required": ["foo", "bar"],
            },
            [
                {
                    "bar": "",
                    "foo": "true",
                },
                {
                    "bar": "",
                    "foo": "null",
                },
                {
                    "bar": "",
                    "foo": ["null", "null"],
                },
                {
                    "bar": "",
                    "foo": "0000",
                },
                {
                    "bar": "true",
                    "foo": "",
                },
                {
                    "bar": "null",
                    "foo": "",
                },
                {
                    "bar": ["null", "null"],
                    "foo": "",
                },
                {
                    "bar": "0000",
                    "foo": "",
                },
                {
                    "bar": "",
                },
                {
                    "foo": "",
                },
            ],
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "null"}},
                "required": ["a"],
                "additionalProperties": {"type": "integer"},
            },
            [
                0,
                0.5,
                "true",
                "null",
                "AAA",
                ["null", "null"],
                {"a": 0},
                {"a": 0.5},
                {"a": "true"},
                {"a": "AAA"},
                {},
                *(
                    {"a": None, "x-schemathesis-additional": value}
                    for value in (0.5, "true", "null", "AAA", ["null", "null"])
                ),
            ],
        ),
        (
            {"type": "object", "maxProperties": 2, "properties": {"a": {"type": "null"}}, "required": ["a"]},
            [
                0,
                0.5,
                "true",
                "null",
                "AAA",
                ["null", "null"],
                {"a": None, "x-schemathesis-additional": 42, "x-schemathesis-additional1": 42},
                {"a": 0},
                {"a": 0.5},
                {"a": "true"},
                {"a": "AAA"},
                {},
            ],
        ),
        (
            {"type": "object", "maxProperties": 1, "additionalProperties": {"type": "integer"}},
            [
                0,
                0.5,
                "true",
                "null",
                "AAA",
                ["null", "null"],
                {"x-schemathesis-additional": 0, "x-schemathesis-additional1": 0},
                *({"x-schemathesis-additional": value} for value in (0.5, "true", "null", "AAA", ["null", "null"])),
            ],
        ),
    ],
)
def test_negative_objects(negative_ctx, schema, expected):
    assert_covers_negative(negative_ctx, schema, expected)


SCHEMA_WITH_PATTERN = {"minLength": 2, "pattern": "^A{2}$"}
# `00` would read as a number, which `pattern` does not constrain.
NOT_AA = "\u00d7\U0010655c\x9b"


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        # Top-level pattern
        (SCHEMA_WITH_PATTERN, ["A", NOT_AA]),
        # Pattern inside nested properties
        (
            {
                "properties": {"user": {"properties": {"id": SCHEMA_WITH_PATTERN}}},
            },
            [{"user": {"id": "A"}}, {"user": {"id": NOT_AA}}],
        ),
        # Multiple patterns in different locations
        (
            {
                "properties": {
                    "id": SCHEMA_WITH_PATTERN,
                    "items": {"items": SCHEMA_WITH_PATTERN},
                },
                "patternProperties": {"^meta_": SCHEMA_WITH_PATTERN},
            },
            [
                {"id": "A", "items": None},
                {"id": NOT_AA, "items": None},
                {"id": None, "items": ["A"]},
                {"id": None, "items": [NOT_AA]},
                {"id": None, "items": None, "meta_": "A"},
                {"id": None, "items": None, "meta_": NOT_AA},
            ],
        ),
        # Pattern inside allOf
        ({"allOf": [SCHEMA_WITH_PATTERN, {"minLength": 5}]}, ["AA", "AAAAA"]),
    ],
)
def test_negative_pattern(negative_ctx, schema, expected):
    covered = cover_schema(negative_ctx, schema)
    assert covered == expected
    assert_unique(covered)


# Nothing satisfies `{"not": {}}`, so the values covering it are described by what they are not, not by their type.
def test_negative_forbidden_schema_description(negative_ctx):
    descriptions = {value.description for value in cover_schema_iter(negative_ctx, {"not": {}})}
    assert "Value is not allowed" in descriptions, descriptions


def test_positive_null_description(positive_ctx):
    assert [value.description for value in cover_schema_iter(positive_ctx, {"type": "null"})] == ["Valid null value"]


def test_negative_not_metadata(ctx_factory):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    assert {
        (value.scenario, value.description, value.location)
        for value in cover_schema_iter(ctx, {"not": {"type": "string"}})
    } == {(CoverageScenario.MATCHES_NOT_SCHEMA, "Value matches the 'not' schema", "/not")}


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"not": {"type": "string"}},
            {(CoverageScenario.DEFAULT_POSITIVE_TEST, "Value not matching the 'not' schema", None)},
        ),
        (
            {"properties": {"name": {"not": {"type": "string"}}}},
            {
                (CoverageScenario.OBJECT_ONLY_REQUIRED, "Object with only required properties", None),
                (CoverageScenario.VALID_OBJECT, "Valid object", None),
                (
                    CoverageScenario.VALID_OBJECT,
                    "Object with valid 'name' value: Value not matching the 'not' schema",
                    None,
                ),
            },
        ),
    ],
    ids=["root", "property"],
)
def test_positive_not_metadata(ctx_factory, schema, expected):
    positive_ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    assert {
        (value.scenario, value.description, value.location) for value in cover_schema_iter(positive_ctx, schema)
    } == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"type": "object", "propertyNames": {"maxLength": 3}},
            [0, 0.5, "true", "null", "AAA", ["null", "null"], {"AAAA": ""}],
        ),
        (
            {"type": "object", "propertyNames": {"pattern": "^[a-z]+$"}},
            [0, 0.5, "true", "null", "AAA", ["null", "null"], {"\x84": ""}],
        ),
    ],
)
def test_negative_property_names(ctx_factory, schema, expected):
    # `propertyNames` arrived in Draft 6; only dialects whose validator enforces it get the negation.
    negative_ctx = ctx_factory(
        generation_modes=[GenerationMode.NEGATIVE], validator_cls=jsonschema_rs.Draft202012Validator
    )
    assert_covers_negative(negative_ctx, schema, expected)


def test_positive_object_respects_property_names(ctx_factory):
    schema = {"type": "object", "properties": {"a": {"type": "null"}}, "propertyNames": {"pattern": "^[0-9]{3}$"}}
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert values
    for value in values:
        assert validator.is_valid(value), value


def test_positive_pattern(positive_ctx):
    schema = {"pattern": r"^[a-zA-Z0-9]{2,4}-\d{4,15}$", "minLength": 7, "maxLength": 20, "type": "string"}
    assert_covers(positive_ctx, schema, ["00-0000", "00-00000", "0000-000000000000000", "000-000000000000000"])


def test_positive_pattern_with_wildcard_prefix_and_digit_limit(positive_ctx):
    # GH-3154: Python's `$` matches before a trailing newline and JSON Schema's does not, so values must fullmatch.
    schema = {"type": "string", "pattern": r"^.*Id,([0-9]{1,10})$"}
    assert cover_schema(positive_ctx, schema) == ["Id,0"]


def test_positive_pattern_with_char_class_and_min_length(positive_ctx):
    # Patterns with bare character classes cannot encode `minLength`; generated strings must still respect it.
    schema = {"pattern": r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$", "minLength": 3, "type": "string"}
    assert cover_schema(positive_ctx, schema) == ["a-0", "a00", "a000"]


def test_property_names_equal_to_string_keywords(ctx_factory):
    # Meta-schemas (e.g. Kubernetes CRD `JSONSchemaProps`) name properties `pattern` / `minLength` / `maxLength`.
    schema = {
        "oneOf": [{"$ref": f"#/{BUNDLE_STORAGE_KEY}/JSONSchemaProps"}],
        BUNDLE_STORAGE_KEY: {
            "JSONSchemaProps": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "minLength": {"type": "integer"},
                    "maxLength": {"type": "integer"},
                },
                "required": ["pattern", "minLength", "maxLength"],
            }
        },
    }
    ctx = ctx_factory(root_schema=schema, generation_modes=[GenerationMode.POSITIVE])
    assert_conform([ctx.generate_from_schema(schema)], schema)


@pytest.mark.parametrize(
    ("pattern", "length"),
    [
        (r"^(?!\s).+@([a-zA-Z0-9_\-\.]+)\.([a-zA-Z]{2,5})$", 256),
        (SPLIT_UUID_PATTERN, 47),
    ],
)
@pytest.mark.parametrize("update_pattern", [update_quantifier, None], ids=["rewrite", "pin-only"])
def test_positive_string_reaches_lengths_far_from_what_the_pattern_emits_naturally(
    ctx_factory, pattern, length, update_pattern
):
    ctx = ctx_factory(generation_modes=[GenerationMode.POSITIVE], update_pattern=update_pattern)
    values = cover_schema(ctx, {"type": "string", "pattern": pattern, "minLength": length, "maxLength": length})
    assert values
    for value in values:
        assert len(value) == length, value
        assert re.search(pattern, value), value


def test_positive_string_conforms_for_a_pattern_the_length_walk_cannot_pin(positive_ctx):
    length = 8
    # These patterns resist the length rewrite, so lengths are drawn, each above what the pattern emits on its own.
    schema = {"type": "string", "pattern": r"^(?=(a))\1[a-z]*$", "minLength": length, "maxLength": length}
    assert_covered_values_conform(positive_ctx, schema)


def test_positive_string_absent_where_a_length_bound_and_a_pattern_shape_neither_path_handles(positive_ctx):
    # The pattern generates alone; a length the rewrite cannot express leaves only draw-and-discard, which never lands.
    pattern = r"^(?>[a-z]+)[0-9]$"
    assert cover_schema(positive_ctx, {"type": "string", "pattern": pattern}) != []
    assert cover_schema(positive_ctx, {"type": "string", "pattern": pattern, "minLength": 8, "maxLength": 8}) == []


@pytest.mark.parametrize(
    ("pattern", "min_length", "max_length"),
    [
        ("", 1, None),
        ("a$", 2, None),
        (r"^(?=.*\S)", 1, None),
    ],
)
def test_positive_string_extends_past_an_unanchored_pattern_match(positive_ctx, pattern, min_length, max_length):
    # `pattern` is a search, so a match shorter than `minLength` still fits inside a longer string.
    schema = {"type": "string", "pattern": pattern, "minLength": min_length}
    if max_length is not None:
        schema["maxLength"] = max_length
    assert_covered_values_conform(positive_ctx, schema)


def test_no_type_violation_when_the_schema_accepts_every_stringified_value(negative_ctx):
    # A query value reaches the server as text, so a schema accepting every string has no type violation.
    assert (
        scenario_values(negative_ctx, {"type": "string", "maxLength": 2147483647}, CoverageScenario.INCORRECT_TYPE)
        == []
    )


def test_negative_multiple_types(negative_ctx):
    schema = {"type": ["integer", "number", "string"]}
    assert not cover_schema(negative_ctx, schema)


def test_positive_multiple_types(positive_ctx):
    # Nullable date-time: string branch must honour `format` (null branch yields `None`).
    schema = {"type": ["string", "null"], "format": "date-time"}
    covered = cover_schema(positive_ctx, schema)
    assert covered == [AnyString(), None]
    assert_conform(covered, schema)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {
                "allOf": [
                    {"minimum": 5},
                ],
            },
            [4],
        ),
        (
            {
                "anyOf": [
                    {"minimum": 5},
                    {"type": "string", "maxLength": 5},
                ],
            },
            [],
        ),
        (
            {
                "allOf": [
                    {
                        "maxLength": 10,
                        "type": "string",
                    },
                    {
                        "anyOf": [
                            {"maxLength": 10},
                            {"type": "null"},
                        ]
                    },
                ]
            },
            # `aaaaaaaaaaa` is the synthesized maxLength violation when the merged allOf can't satisfy length-11.
            ["AAAAAAAAAAA", "aaaaaaaaaaa"],
        ),
    ],
)
def test_negative_combinators(negative_ctx, schema, expected):
    covered = cover_schema(negative_ctx, schema)
    for exp in expected if isinstance(expected, tuple) else (expected,):
        if covered == exp:
            assert_unique(covered)
            assert_not_conform(covered, schema)
            break
    else:
        pytest.fail(f"Expected value didn't match\nGot: {covered!r}\nExpected: {expected!r}")


@pytest.mark.parametrize(
    ["schema", "expected"],
    [
        (
            {
                "anyOf": [
                    {"type": "number"},
                    {"type": "null"},
                ]
            },
            [
                False,
                "AAA",
                [
                    None,
                    None,
                ],
                {},
            ],
        ),
        (
            {
                "oneOf": [
                    {"type": "number"},
                    {"type": "integer"},
                    {"type": "null"},
                ]
            },
            [
                False,
                "AAA",
                [
                    None,
                    None,
                ],
                {},
                # Matching both, "number" and "integer", hence invalid
                0,
            ],
        ),
    ],
)
def test_negative_one_of(ctx_factory, schema, expected):
    # See GH-2975
    negative_ctx = ctx_factory(
        root_schema=schema,
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    covered = cover_schema(negative_ctx, schema)
    assert_not_conform(covered, schema)
    assert covered == expected


def test_escaped_class_after_hyphen_is_negated(negative_ctx):
    schema = {"type": "string", "pattern": "^[A-Za-z0-9]$|^[A-Za-z0-9][\\w-\\.]*[A-Za-z0-9]$"}
    covered = cover_schema(negative_ctx, schema)
    assert covered
    assert_not_conform(covered, schema)


@pytest.mark.filterwarnings("ignore::UserWarning")
def test_unsupported_patterns(negative_ctx):
    pattern = "^[-._\\p{Tibetan}\\p{N}]+$"
    assert cover_schema(negative_ctx, {"type": "string", "pattern": pattern}) == []
    assert not cover_schema(negative_ctx, {"patternProperties": {pattern: {"type": "string"}}})


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "integer", "format": "int32"}, [0, 2**63]),
        ({"type": "string", "format": "unknown"}, [""]),
    ],
)
def test_ignoring_unknown_formats(positive_ctx, schema, expected):
    assert cover_schema(positive_ctx, schema) == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string", "minLength": 5, "maxLength": 10}, {"/minLength", "/maxLength", "/type"}),
        (
            {"type": "array", "items": [{"type": "integer"}, {"type": "string", "minLength": 2}]},
            {"/items/0/type", "/items/1/type", "/items/1/minLength", "/type"},
        ),
        ({"anyOf": [{"type": "integer"}, {"type": "boolean"}]}, {"/anyOf/0/type"}),
    ],
)
def test_negative_value_locations(negative_ctx, schema, expected):
    assert {v.location for v in cover_schema_iter(negative_ctx, schema)} == expected


def test_negative_prefix_items_locations(ctx_factory):
    negative_ctx = ctx_factory(
        generation_modes=[GenerationMode.NEGATIVE], validator_cls=jsonschema_rs.Draft202012Validator
    )
    schema = {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string", "minLength": 2}]}
    assert {v.location for v in cover_schema_iter(negative_ctx, schema)} == {
        "/prefixItems/0/type",
        "/prefixItems/1/type",
        "/prefixItems/1/minLength",
        "/type",
    }


# Scenario, description and location are what failure reports show for a generated value.
def test_negative_value_scenario_description_and_location(ctx_factory):
    expected = {
        (CoverageScenario.INCORRECT_TYPE, "Enum value with type mismatching the declared 'type'", "/enum"),
        (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
        (CoverageScenario.INVALID_ENUM_VALUE, "Invalid enum value", "/enum"),
    }
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert {
        (value.scenario, value.description, value.location)
        for value in cover_schema_iter(ctx, {"type": "string", "enum": ["a", 1]})
    } == expected


def test_generate_large_string(positive_ctx):
    schema = {
        "properties": {
            "name": {"maxLength": 4000, "minLength": 1, "pattern": "^[\\w\\W]+$", "type": "string"},
        },
        "required": ["name"],
        "type": "object",
    }
    assert cover_schema(positive_ctx, schema) == [
        {"name": "0"},
        {"name": "00"},
        {"name": "0" * 4000},
        {"name": "0" * 3999},
    ]


def test_generate_very_large_string(negative_ctx):
    schema = {
        "properties": {
            "name": {"maxLength": 10000, "minLength": 1, "pattern": "^[\\w\\W]*$", "type": "string"},
        },
        "required": ["name"],
        "type": "object",
    }

    assert 10001 in {
        len(item["name"])
        for item in cover_schema(negative_ctx, schema)
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }


def test_oversized_string_still_matches_an_ambiguous_pattern(negative_ctx):
    # A group spanning two lengths has no quantifier range to pin, so the rewrite works the length into the pattern.
    pattern = "^([a-z]{2}|[a-z]{3})+$"
    schema = {"type": "string", "pattern": pattern, "maxLength": 10}
    values = scenario_values(negative_ctx, schema, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    assert values
    for value in values:
        assert len(value) == 11, value
        assert re.search(pattern, value), value


def test_large_string_with_complex_pattern(negative_ctx):
    schema = {
        "maxLength": 4000,
        "minLength": 1,
        "pattern": "^question\\.custom\\.[^,]+(?:,question\\.custom\\.[^,]+)*$",
        "type": "string",
    }
    assert cover_schema(negative_ctx, schema) == [
        "0" * 4001,
        "",
        "0",
        0,
        0.5,
        "true",
        "null",
        [
            "null",
            "null",
        ],
    ]


def test_deeply_nested_values(positive_ctx):
    schema = {
        "properties": {
            "customer": {
                "properties": {
                    "contacts": {
                        "properties": {
                            "contact": {
                                "items": {
                                    "properties": {
                                        "name": {
                                            "maxLength": 10,
                                            "minLength": 1,
                                            "type": "string",
                                        },
                                        "phone": {
                                            "items": {
                                                "properties": {
                                                    "phoneNumber": {
                                                        "maxLength": 15,
                                                        "minLength": 1,
                                                        "type": "string",
                                                    }
                                                },
                                                "type": "object",
                                            },
                                            "type": "array",
                                        },
                                    },
                                    "required": ["name"],
                                    "type": "object",
                                },
                                "type": "array",
                            }
                        },
                        "type": "object",
                    }
                },
                "type": "object",
            },
        },
        "type": "object",
    }
    assert cover_schema(positive_ctx, schema) == [
        {
            "customer": {
                "contacts": {
                    "contact": [],
                },
            },
        },
        {},
        {
            "customer": {},
        },
        {
            "customer": {
                "contacts": {},
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0",
                            "phone": [],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0",
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "00",
                            "phone": [],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0000000000",
                            "phone": [],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "000000000",
                            "phone": [],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0",
                            "phone": [
                                {
                                    "phoneNumber": "0",
                                },
                            ],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0",
                            "phone": [
                                {},
                            ],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0",
                            "phone": [
                                {
                                    "phoneNumber": "00",
                                },
                            ],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0",
                            "phone": [
                                {
                                    "phoneNumber": "000000000000000",
                                },
                            ],
                        },
                    ],
                },
            },
        },
        {
            "customer": {
                "contacts": {
                    "contact": [
                        {
                            "name": "0",
                            "phone": [
                                {
                                    "phoneNumber": "00000000000000",
                                },
                            ],
                        },
                    ],
                },
            },
        },
    ]


def test_large_arrays(negative_ctx):
    schema = {
        "properties": {
            "questions": {
                "items": {
                    "properties": {
                        "id": {"minLength": 6, "pattern": "^[0-9]+$", "type": "string"},
                    },
                    "required": ["id"],
                    "type": "object",
                    "additionalProperties": False,
                },
                "maxItems": 500,
                "minItems": 0,
                "type": "array",
            },
        },
        "type": "object",
    }

    assert 501 in {
        len(item["questions"])
        for item in cover_schema(negative_ctx, schema)
        if isinstance(item, dict) and isinstance(item["questions"], list)
    }


def test_large_arrays_nested(negative_ctx):
    schema = {
        "properties": {
            "questions": {
                "items": {
                    "properties": {
                        "answers": {
                            "items": {
                                "type": "null",
                            },
                            "maxItems": 100,
                            "type": "array",
                        },
                        "id": {"minLength": 6, "pattern": "^[0-9]+$", "type": "string"},
                    },
                    "required": ["id"],
                    "type": "object",
                },
                "maxItems": 500,
                "minItems": 1,
                "type": "array",
            },
        },
        "required": ["questions"],
        "type": "object",
    }

    assert 501 in {
        len(item["questions"])
        for item in cover_schema(negative_ctx, schema)
        if isinstance(item, dict) and isinstance(item.get("questions"), list)
    }


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"$defs": {"SimpleString": {"type": "string", "minLength": 2}}, "$ref": "#/$defs/SimpleString"},
            ["00", "000"],
        ),
        (
            {
                "$defs": {"Anything": True},
                "$ref": "#/$defs/Anything",
            },
            [
                None,
                True,
                False,
                "",
                0,
                2**63,
                [
                    None,
                    None,
                ],
                {},
            ],
        ),
    ],
    ids=["basic", "bool"],
)
def test_positive_bundled_schema_refs(positive_ctx, schema, expected):
    positive_ctx.root_schema = schema
    assert_covers(positive_ctx, schema, expected)


def test_negative_bundled_schema_refs(negative_ctx):
    schema = {"$defs": {"PositiveInt": {"type": "integer", "minimum": 1}}, "$ref": "#/$defs/PositiveInt"}
    negative_ctx.root_schema = schema
    assert_covers_negative(negative_ctx, schema, [0.5, "true", "null", "AAA", ["null", "null"], "", 0])


def test_not_schema_generation_modes_consistency(ctx_factory):
    schema = {"not": {"type": "string", "maxLength": 10}}
    min_expected_negative_count = 1
    negative_ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    negative_mode_values = list(cover_schema_iter(negative_ctx, schema))

    negative_only_negative = [v for v in negative_mode_values if v.generation_mode == GenerationMode.NEGATIVE]
    negative_only_positive = [v for v in negative_mode_values if v.generation_mode == GenerationMode.POSITIVE]

    all_ctx = ctx_factory(
        location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE, GenerationMode.NEGATIVE]
    )
    all_mode_values = list(cover_schema_iter(all_ctx, schema))

    all_negative = [v for v in all_mode_values if v.generation_mode == GenerationMode.NEGATIVE]
    all_positive = [v for v in all_mode_values if v.generation_mode == GenerationMode.POSITIVE]

    negative_only_count = len(negative_only_negative)
    all_negative_count = len(all_negative)

    assert negative_only_count >= min_expected_negative_count, (
        f"Expected at least {min_expected_negative_count} negative cases in negative mode, "
        f"but got {negative_only_count}"
    )
    assert all_negative_count >= min_expected_negative_count, (
        f"Expected at least {min_expected_negative_count} negative cases in all mode, but got {all_negative_count}"
    )

    assert negative_only_count == all_negative_count, (
        f"Negative mode generated {negative_only_count} negative cases, "
        f"but all mode generated {all_negative_count} negative cases. "
    )

    assert len(all_positive) > 0, "All mode should generate positive cases for 'not' schemas"

    assert len(negative_only_positive) == 0, (
        f"Negative mode should not generate positive cases, but got {len(negative_only_positive)}"
    )


def test_generate_from_schema_reflects_bundle_mutations(ctx_factory):
    # Without pattern rewriting the bundle is used as-is, so replacing a definition in it is visible to later draws.
    schema = {
        "oneOf": [{"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema1"}],
        BUNDLE_STORAGE_KEY: {"schema1": {"type": "integer"}},
    }

    def make_context():
        return ctx_factory(root_schema=schema, generation_modes=[GenerationMode.POSITIVE], update_pattern=None)

    assert isinstance(make_context().generate_from_schema(schema), int)

    schema[BUNDLE_STORAGE_KEY]["schema1"] = {"type": "string"}

    assert isinstance(make_context().generate_from_schema(schema), str)


@pytest.mark.parametrize(
    ("fmt", "pattern", "length"),
    [("email", r"^[^@]+@[^@]+\.[^@]+$", 63), ("uri", r"^https?://.+$", 100), ("date-time", r"^.+T.+$", 26)],
)
def test_bounded_format_pattern_keeps_exact_length(ctx_factory, fmt, pattern, length):
    ctx = ctx_factory(update_pattern=None)
    schema = {
        "type": "string",
        "format": fmt,
        "pattern": pattern,
        "minLength": length,
        "maxLength": length,
    }
    value = ctx.generate_from_schema(schema)
    assert len(value) == length
    assert_conform([value], schema)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string", "format": "email", "pattern": r"^ab@example\.com$", "maxLength": 14}, "ab@example.com"),
        # The URI generator cannot produce such a short value at all.
        ({"type": "string", "format": "uri", "pattern": "^a:b$", "maxLength": 3}, "a:b"),
        ({"type": "string", "format": "binary", "pattern": "^ab+$", "maxLength": 5}, "ab"),
    ],
)
def test_bounded_format_candidate_rejected_by_pattern_uses_regex(positive_ctx, schema, expected):
    # With a one-character email local part, the literal pattern must still produce its only valid value.
    assert positive_ctx.generate_from_schema(schema) == expected


def test_bounded_pattern_does_not_use_builtin_for_custom_format(positive_ctx):
    positive_ctx.custom_formats = {**positive_ctx.custom_formats, "email": st.just("custom@example.com")}
    schema = {"type": "string", "format": "email", "pattern": r"^[^@]+@[^@]+\.[^@]+$", "maxLength": 254}
    assert positive_ctx.generate_from_schema(schema) == "0@0.0"


def test_unanchored_pattern_boundary_lengths_conform(positive_ctx):
    schema = {"type": "string", "pattern": "[A-Za-z][A-Za-z0-9_.-]*", "minLength": 1, "maxLength": 255}
    covered = list(_positive_string(positive_ctx, schema))
    assert covered
    assert_conform(covered, schema)


def test_items_false_with_prefix_items(ctx_factory):
    # `prefixItems` arrived with 2020-12, which is the dialect the crash this guards was reported under.
    ctx = ctx_factory(generation_modes=[GenerationMode.POSITIVE], validator_cls=jsonschema_rs.Draft202012Validator)
    schema = {
        "type": "array",
        "items": False,
        "prefixItems": [{"type": "string"}, {"type": "string"}],
    }
    assert_covers(ctx, schema, [[]])


def test_negative_prefix_items(negative_ctx):
    schema = {
        "type": "array",
        "items": [{"type": "integer"}, {"type": "boolean"}],
    }
    covered = cover_schema(negative_ctx, schema)
    assert_unique(covered)
    assert_not_conform(covered, schema)
    arrays = [v for v in covered if isinstance(v, list)]
    assert len(arrays) > 0
    # Arrays keep the length of the `items` tuple.
    for arr in arrays:
        assert len(arr) == 2


def test_negative_binary_string_type_violation(ctx_factory):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    schema = {
        "type": "object",
        "properties": {
            "key": {"type": "string"},
            "value": {"type": "string", "format": "binary"},
        },
        "required": ["key", "value"],
    }
    covered = cover_schema(ctx, schema)
    assert_unique(covered)
    non_string_values = [
        v for v in covered if isinstance(v, dict) and "value" in v and not isinstance(v["value"], ((str, bytes)))
    ]
    assert len(non_string_values) > 0, "Should generate non-string type violations for binary format"
    assert_not_conform(covered, schema)


def test_negative_oneof_with_binary_format_items(ctx_factory):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    schema = {
        "oneOf": [
            {
                "type": "array",
                "items": {"type": "string", "format": "binary"},
                "maxItems": 10,
            },
            {"type": "string"},
        ]
    }
    covered = cover_schema(ctx, schema)
    assert covered
    assert_unique(covered)


def test_anyof_with_required_constraints(positive_ctx):
    # See GH-3520
    schema = {
        "type": "object",
        "anyOf": [
            {"required": ["name"]},
            {"required": ["id"]},
        ],
        "properties": {
            "type": {"type": "string"},
            "id": {"type": "string"},
            "name": {"type": "string"},
        },
    }
    covered = cover_schema(positive_ctx, schema)
    assert covered == [
        {"type": "", "id": "", "name": ""},
        {"id": "", "name": ""},
        {"type": "", "name": ""},
        {"name": ""},
        {"type": "", "id": "", "name": ""},
        {"id": "", "name": ""},
        {"type": "", "id": ""},
        {"id": ""},
    ]
    assert_conform(covered, schema)


def test_merge_with_parent_context_merges_required_lists(positive_ctx):
    # Parent and sub `required` lists merge.
    schema = {
        "type": "object",
        "required": ["type"],
        "anyOf": [
            {"required": ["name"]},
        ],
        "properties": {
            "type": {"type": "string"},
            "name": {"type": "string"},
        },
    }
    covered = cover_schema(positive_ctx, schema)
    assert_conform(covered, schema)
    assert all("type" in v and "name" in v for v in covered if isinstance(v, dict))


def test_inline_sub_with_own_properties_is_merged_with_parent(positive_ctx):
    # A branch with its own `properties` is still checked against the parent's; both sets appear together.
    schema = {
        "type": "object",
        "properties": {
            "parent_field": {"type": "string"},
        },
        "anyOf": [
            {
                "properties": {"id": {"type": "integer"}},
            },
        ],
    }
    covered = cover_schema(positive_ctx, schema)
    assert_conform(covered, schema)
    assert covered == [
        {"parent_field": "", "id": 0},
        {"id": 0},
        {"parent_field": ""},
        {},
        {"parent_field": "", "id": 2**63},
    ]


def test_no_property_nesting_with_ref_oneof(ctx_factory):
    # See GH-3584
    # `oneOf` `$ref` branches must not nest objects like {config: {config: {...}}}.
    schema = {
        "type": "object",
        "properties": {
            "config": {
                "oneOf": [
                    {"$ref": "#/x-bundled/schema1"},
                    {"$ref": "#/x-bundled/schema2"},
                ],
            },
        },
        "required": ["config"],
        "x-bundled": {
            "schema1": {
                "type": "object",
                "properties": {"value": {"type": "integer"}},
                "required": ["value"],
            },
            "schema2": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    }
    ctx = ctx_factory(root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    covered = cover_schema(ctx, schema)
    assert_conform(covered, schema)
    assert covered == [
        {"config": {"value": 0}},
        {"config": {"value": 2**63}},
        {"config": {"name": ""}},
        {"config": {"name": OVERSIZED}},
    ]


def test_ref_to_additive_schema_inherits_parent_properties(ctx_factory):
    # A property-less `$ref` branch inherits parent properties; `{"name": ""}` fits the first of the two anyOf branches.
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "id": {"type": "integer"},
        },
        "required": ["name"],
        "anyOf": [
            {"required": ["name"]},
            {"$ref": "#/x-bundled/extra_required"},
        ],
        "x-bundled": {
            "extra_required": {"required": ["id"]},
        },
    }
    ctx = ctx_factory(root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    covered = cover_schema(ctx, schema)
    assert_conform(covered, schema)
    assert covered == [
        {"name": "", "id": 0},
        {"name": ""},
        {"name": OVERSIZED, "id": 0},
        {"name": "", "id": 2**63},
        {"name": "", "id": 0},
        {"name": OVERSIZED, "id": 0},
        {"name": "", "id": 2**63},
    ]


def test_negative_unique_items_on_scalar_param_emits_both_polarities(negative_ctx):
    # Scalar params with `uniqueItems` need both duplicate and unique pairs to cover both polarities.
    schema = {"type": "integer", "uniqueItems": True}
    covered = [v for v in cover_schema(negative_ctx, schema) if isinstance(v, list)]
    assert any(len(array) == 2 and array[0] == array[1] for array in covered), covered
    assert any(len(array) == 2 and array[0] != array[1] for array in covered), covered


def test_array_with_unique_items_enum_not_violated(positive_ctx):
    schema = {
        "type": "array",
        "items": {"enum": ["A", "B", "C"]},
        "uniqueItems": True,
        "minItems": 3,
        "maxItems": 3,
    }
    covered = cover_schema(positive_ctx, schema)
    assert_conform(covered, schema)
    # Every enum variant leads at least one array.
    first_elements = {arr[0] for arr in covered if arr}
    assert first_elements == {"A", "B", "C"}


def test_oneof_branch_honors_sibling_items(ctx_factory):
    positive_ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    schema = {
        "type": "object",
        "required": ["entrypoint"],
        "properties": {
            "entrypoint": {
                "items": {"type": "string"},
                "oneOf": [{"type": "array", "items": {}}, {"type": "string"}],
            }
        },
    }
    covered = cover_schema(positive_ctx, schema)
    assert_conform(covered, schema)
    assert covered == [
        {"entrypoint": ""},
        {"entrypoint": [""]},
        {"entrypoint": []},
        {"entrypoint": [OVERSIZED]},
        {"entrypoint": OVERSIZED},
    ]


IF_THEN_ELSE_SCHEMA = {
    "type": "object",
    "properties": {"kind": {"type": "string"}, "value": {}},
    "required": ["kind"],
    "if": {"properties": {"kind": {"const": "number"}}},
    "then": {"properties": {"value": {"type": "integer"}}, "required": ["value"]},
    "else": {"properties": {"value": {"type": "string"}}, "required": ["value"]},
}


def test_positive_if_then_else_emits_only_conforming_cases(ctx_factory):
    # Body context applies the parent-validator gate; query context skips it.
    positive_ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    rewritten = transform(IF_THEN_ELSE_SCHEMA, to_json_schema, nullable_keyword="x-nullable")
    validator = jsonschema_rs.Draft202012Validator(IF_THEN_ELSE_SCHEMA)
    cases = cover_schema(positive_ctx, rewritten)
    invalid = [c for c in cases if not validator.is_valid(c)]
    assert not invalid, f"positive cases violate if/then/else: {invalid}"
    assert any(isinstance(c, dict) and c.get("kind") == "number" for c in cases), "then-branch case missing"
    assert any(isinstance(c, dict) and c.get("kind") != "number" for c in cases), "else-branch case missing"


def test_negative_if_then_else_violates_branches(ctx_factory):
    negative_ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    rewritten = transform(IF_THEN_ELSE_SCHEMA, to_json_schema, nullable_keyword="x-nullable")
    validator = jsonschema_rs.Draft202012Validator(IF_THEN_ELSE_SCHEMA)
    cases = cover_schema(negative_ctx, rewritten)
    invalid = [c for c in cases if isinstance(c, dict) and not validator.is_valid(c)]
    assert invalid, "no negative cases violate the conditional"


def test_negative_allof_with_unmergeable_branches_terminates(negative_ctx):
    # `contains` with conflicting item types prevents canonicalish from merging the `allOf`.
    schema = {
        "allOf": [
            {"type": "object", "properties": {"arr": {"type": "array", "contains": {"type": "string"}}}},
            {"type": "object", "properties": {"arr": {"type": "array", "contains": {"type": "integer"}}}},
        ],
    }
    list(cover_schema_iter(negative_ctx, schema))


def test_minitems_one_yields_empty_array_negative_with_unresolvable_items(negative_ctx):
    schema = {"type": "array", "minItems": 1, "items": {"$ref": "#/components/schemas/Missing"}}
    assert scenario_values(negative_ctx, schema, CoverageScenario.ARRAY_BELOW_MIN_ITEMS) == [[]]


def test_negative_properties_baseline_emission(ctx_factory):
    schema = {
        "type": "array",
        "items": {"type": "object"},
        "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
        "required": ["key", "value"],
    }
    # Without object in the outer `type`, a bare template joins per-leaf negatives; with it, the positive path has one.
    negative_ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    inner_validator = jsonschema_rs.Draft7Validator(
        {
            "type": "object",
            "properties": schema["properties"],
            "required": schema["required"],
        }
    )
    cases = cover_schema(negative_ctx, schema)
    baselines = [c for c in cases if isinstance(c, dict) and inner_validator.is_valid(c)]
    assert baselines, f"no baseline emitted: {cases}"
    leaf_negatives = [c for c in cases if isinstance(c, dict) and not inner_validator.is_valid(c) and c != {}]
    assert leaf_negatives, f"per-leaf negatives lost: {cases}"


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "integer"}, [2**63]),
        ({"type": "integer", "not": {"minimum": 2**62}}, []),
    ],
    ids=["integer", "not"],
)
def test_large_number_for_unbounded_numbers(ctx_factory, schema, expected):
    ctx = ctx_factory(generation_modes=[GenerationMode.POSITIVE], validator_cls=jsonschema_rs.Draft7Validator)
    assert scenario_values(ctx, schema, CoverageScenario.LARGE_NUMBER) == expected


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "number", "minimum": 0, "maximum": 10, "not": {"minimum": 10, "maximum": 10}},
        {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 3, "not": {"maxItems": 1}},
    ],
    ids=["number", "array"],
)
def test_positive_values_respect_sibling_not(positive_ctx, schema):
    assert_covered_values_conform(positive_ctx, schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "pattern": "[0-9]+", "anyOf": [{"minLength": 2}]},
        {"type": "array", "items": {"type": "integer"}, "oneOf": [{"minItems": 2}, {"maxItems": 0}]},
    ],
    ids=["string", "one-of-array"],
)
def test_positive_values_respect_sibling_combinators(positive_ctx, schema):
    assert_covered_values_conform(positive_ctx, schema)


def test_negative_pattern_with_min_length_above_max_length_skips_pattern_violation(negative_ctx):
    schema = {"type": "string", "minLength": 1, "maxLength": 0, "pattern": "^[a-z]+$"}
    values = cover_schema(negative_ctx, schema)
    assert values
    assert_not_conform(values, schema)


# Past 2**53 a unit step vanishes in float arithmetic, leaving the "violating" value equal to the bound.
def test_negative_numeric_boundary_steps_past_large_float_bounds(negative_ctx):
    schema = {"minimum": -5.151020255852562e16}
    values = cover_schema(negative_ctx, schema)
    assert values
    assert_not_conform(values, schema)


# Servers that read numbers as doubles round integers past 2**53, possibly back onto a valid value.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "integer", "maximum": 2**53},
        {"type": "integer", "exclusiveMaximum": 2**53 + 1},
        {"type": "integer", "multipleOf": 2, "minimum": 2**53},
        {"type": "integer", "multipleOf": 2, "minimum": 10**400},
    ],
    ids=["maximum", "exclusive-maximum", "multiple-of-minimum", "multiple-of-beyond-double-range"],
)
def test_negative_numeric_values_past_2_53_stay_invalid_when_read_as_doubles(ctx_factory, schema):
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[GenerationMode.NEGATIVE])
    validator = jsonschema_rs.Draft202012Validator(schema)
    scenarios = {
        CoverageScenario.VALUE_ABOVE_MAXIMUM,
        CoverageScenario.VALUE_BELOW_MINIMUM,
        CoverageScenario.NOT_MULTIPLE_OF,
    }
    values = [value.value for value in cover_schema_iter(ctx, schema) if value.scenario in scenarios]
    assert values
    for value in values:
        assert not validator.is_valid(value), value
        # Beyond the double range a server reads the value as infinity, which no bound or multiple allows.
        assert abs(value) > sys.float_info.max or not validator.is_valid(float(value)), value


# Bundled names restart per operation, so the same `$ref` refers to different targets in different operations.
def test_positive_values_follow_each_schema_own_reference_target(ctx_factory):
    for target in ({"type": "integer"}, {"type": "null"}):
        schema = {
            "type": "object",
            "properties": {"a": {"type": "array", "items": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema1"}, "minItems": 1}},
            BUNDLE_STORAGE_KEY: {"schema1": target},
        }
        ctx = ctx_factory(
            root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE]
        )
        values = cover_schema(ctx, schema)
        assert values
        assert_conform(values, schema)


# Integer multiples of `p/q` are exactly the multiples of `p`; a float step must not leak into the values.
@pytest.mark.parametrize(
    "schema",
    [{"type": "integer", "multipleOf": 0.5}, {"type": "integer", "multipleOf": 0.3, "minimum": 1, "maximum": 7}],
    ids=["unbounded", "bounded"],
)
def test_positive_integer_with_fractional_multiple_of_stays_on_the_integer_grid(positive_ctx, schema):
    values = cover_schema(positive_ctx, schema)
    assert values and all(isinstance(value, int) for value in values), values
    assert_conform(values, schema)


# A required name outside `properties` must match a `patternProperties` entry's schema, else `additionalProperties`.
@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "properties": {"a": {"type": "null"}},
            "required": ["a", "b"],
            "additionalProperties": {"type": "boolean"},
        },
        {
            "type": "object",
            "properties": {"x": {"type": "null"}},
            "required": ["ab"],
            "patternProperties": {"^a": {"type": "boolean"}},
            "additionalProperties": {"type": "string"},
        },
        {"type": "array", "contains": {"type": "object", "properties": {"x": {"type": "null"}}, "required": ["a"]}},
    ],
    ids=["additional-properties", "pattern-properties", "contains"],
)
def test_positive_required_name_outside_properties_takes_its_governing_schema(positive_ctx, schema):
    assert_covered_values_conform(positive_ctx, schema)


def test_positive_object_keeps_property_sweep_within_max_properties(positive_ctx):
    assert_covered_values_conform(
        positive_ctx, {"type": "object", "properties": {"a": {"type": "null"}}, "maxProperties": 0}
    )


# Both forms of a bound apply; the resolved window is the tighter one, here empty.
def test_positive_number_with_both_bound_forms_keeps_the_tighter_one(ctx_factory):
    schema = {
        "type": "integer",
        "minimum": 8,
        "maximum": -7,
        "exclusiveMinimum": -8,
        "exclusiveMaximum": 5,
        "multipleOf": 2,
    }
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[GenerationMode.POSITIVE])
    assert_conform(cover_schema(ctx, schema), schema)


# The template may inflate `required`, never relax it: an unsatisfiable optional object must stay absent.
def test_positive_object_omits_optional_property_whose_schema_requires_an_undeclared_name(positive_ctx):
    schema = {
        "type": "object",
        "properties": {
            "a": {
                "type": "object",
                "properties": {"b": {"type": "null"}},
                "additionalProperties": False,
                "required": ["a"],
            }
        },
    }
    assert cover_schema(positive_ctx, schema) == [{}]


def test_positive_object_omits_optional_property_whose_schema_requires_a_forbidden_name(positive_ctx):
    schema = {
        "type": "object",
        "properties": {"a": {"type": "object", "properties": {"a": {"not": {}}}, "required": ["a"]}},
    }
    assert cover_schema(positive_ctx, schema) == [{}]


# A float32-parsing server narrows the value; the boundary negative must still fall outside after narrowing.
def test_negative_float_boundary_survives_float32_narrowing(negative_ctx):
    bound = 1e10
    schema = {"type": "number", "format": "float", "maximum": bound}
    scenario = CoverageScenario.VALUE_ABOVE_MAXIMUM
    values = scenario_values(negative_ctx, schema, scenario)
    assert values
    for value in values:
        narrowed = to_float32(float(value))
        assert narrowed > to_float32(bound), value


# Integer bounds step to the next integer inside the type; no value lies past the largest finite float.
@pytest.mark.parametrize(
    ("schema", "above", "below"),
    [
        ({"type": ["integer", "null"], "maximum": 5.5, "minimum": 1.5}, [6], [1]),
        ({"type": "number", "format": "float", "minimum": -3.4028234663852886e38}, [], []),
        ({"type": "number", "minimum": -1.7976931348623157e308, "maximum": 1.7976931348623157e308}, [], []),
    ],
    ids=["integer-union", "float32-lowest", "float64-extremes"],
)
def test_negative_numeric_bound_values(ctx_factory, schema, above, below):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, schema, CoverageScenario.VALUE_ABOVE_MAXIMUM) == above
    assert scenario_values(ctx, schema, CoverageScenario.VALUE_BELOW_MINIMUM) == below


# Past the generation buffer there is no object worth building, let alone one key per unit of `maxProperties`.
def test_negative_max_properties_past_the_buffer_is_skipped(negative_ctx):
    schema = {"type": "object", "maxProperties": 40_000}
    scenarios = {generated.scenario for generated in cover_schema_iter(negative_ctx, schema)}
    assert CoverageScenario.OBJECT_ABOVE_MAX_PROPERTIES not in scenarios


# Draft 4 reads `1.0` as a number, not an integer, so an integer's boundary value must be written as one.
def test_positive_integer_boundaries_are_integers(positive_ctx):
    values = cover_schema(positive_ctx, {"type": "integer", "minimum": -5.151020255852562e16})
    assert values and all(isinstance(value, int) for value in values), values


# A minimum size past the buffer excludes its type, combinator or not; the other types stay (long strings are padded).
@pytest.mark.parametrize(
    ("schema", "expected_types"),
    [
        ({"minItems": 32769, "anyOf": [{"type": "string"}, {"type": "array"}]}, {str}),
        ({"minProperties": 32769, "anyOf": [{"type": "integer"}, {"type": "object"}]}, {int}),
    ],
    ids=["items", "properties"],
)
def test_positive_minimum_size_past_the_buffer_beside_a_combinator(positive_ctx, schema, expected_types):
    values = cover_schema(positive_ctx, schema)
    assert {type(value) for value in values} == expected_types, values
    assert_conform(values, schema)


# A minimum size above the maximum size excludes the container; filling to the minimum would exceed the maximum.
@pytest.mark.parametrize(
    "schema",
    [
        {"maxItems": 0, "minItems": 65},
        {"type": "array", "maxItems": 3, "minItems": 65},
        {"type": "object", "maxProperties": 3, "minProperties": 65},
    ],
    ids=["untyped-items", "typed-items", "typed-properties"],
)
def test_positive_large_minimum_size_respects_the_maximum_size(positive_ctx, schema):
    assert_conform(cover_schema(positive_ctx, schema), schema)


# The filler starts from an object even where the schema allows other types too.
def test_positive_large_min_properties_under_a_type_list_still_fills_an_object(positive_ctx):
    schema = {
        "type": "object",
        "properties": {"p": {"type": ["null", "object"], "minProperties": 65}},
        "required": ["p"],
    }
    values = cover_schema(positive_ctx, schema)
    assert any(isinstance(value["p"], dict) and len(value["p"]) >= 65 for value in values), values
    assert_conform(values, schema)


# One drawn element repeated fills a large `minItems`, `items` declared or not; past the buffer nothing is built.
@pytest.mark.parametrize(
    ("schema", "lengths"),
    [
        ({"type": "array", "minItems": 9000}, {9000, 9001}),
        ({"minItems": 9000}, {9000, 9001}),
    ],
    ids=["undeclared-items", "untyped"],
)
def test_positive_array_min_items_is_filled_within_the_buffer(positive_ctx, schema, lengths):
    arrays = [value for value in cover_schema(positive_ctx, schema) if isinstance(value, list)]
    assert {len(value) for value in arrays} == lengths
    assert_conform(arrays, schema)


# A value the operation's draft rejects must not slip through because a newer draft cannot read the schema at all.
def test_positive_enum_values_are_checked_by_the_operation_draft(positive_ctx):
    schema = {"enum": [[]], "minItems": 1, "minimum": 0, "exclusiveMinimum": True}
    assert cover_schema(positive_ctx, schema) == []


# One drawn value under synthesized names fills a large `minProperties`; declared names keep their own schemas.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "minProperties": 1000},
        {"type": "object", "minProperties": 1000, "additionalProperties": {"type": "integer"}},
    ],
    ids=["free", "typed-additional"],
)
def test_positive_object_min_properties_is_filled_within_the_buffer(positive_ctx, schema):
    objects = [value for value in cover_schema(positive_ctx, schema) if isinstance(value, dict)]
    assert objects and all(len(value) >= 1000 for value in objects), [len(value) for value in objects]
    assert_conform(objects, schema)


# A positive flipped out of `not` is still checked against the outer keywords, as the operation's draft reads them.
def test_positive_flipped_from_not_is_checked_by_the_operation_draft(positive_ctx):
    schema = {"type": "string", "maxLength": 2, "minimum": 0, "exclusiveMinimum": True, "not": {"enum": ["ab"]}}
    validator = jsonschema_rs.Draft4Validator(schema)
    for value in cover_schema(positive_ctx, schema):
        validator.validate(value)


# Multiples past the decimal context's precision are still exact, and only a multiple a float holds exactly is emitted.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "number", "maximum": 1e30, "multipleOf": 3.0},
        {"type": "number", "minimum": 2**60, "maximum": 2**61, "multipleOf": 1 / 3},
        {"type": "number", "maximum": -1.7976931348623157e308, "multipleOf": 0.5},
        {"type": "number", "minimum": 1.7976931348623157e308, "multipleOf": 0.5},
    ],
    ids=["maximum", "no-float-nearby", "maximum-at-largest-float", "minimum-at-largest-float"],
)
def test_positive_number_multiples_past_decimal_precision(ctx_factory, schema):
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[GenerationMode.POSITIVE])
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert values
    for value in values:
        assert validator.is_valid(value), value


# Past 2**53 the validator reads a float bound as the integer it holds, so integer steps start from that integer.
@pytest.mark.parametrize(
    ("schema", "mode"),
    [
        ({"type": "integer", "maximum": -5.151020255852562e16}, GenerationMode.POSITIVE),
        (
            {"type": "integer", "minimum": -5.151020255852562e16, "exclusiveMinimum": -5.151020255852562e16},
            GenerationMode.POSITIVE,
        ),
    ],
    ids=["maximum", "both-minimums"],
)
def test_integer_steps_past_float_bounds_follow_the_exact_value(ctx_factory, schema, mode):
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[mode])
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert values
    for value in values:
        assert validator.is_valid(value) == (mode == GenerationMode.POSITIVE), value


# A multiple sits inside a pinned float bound only when both are read the way the validator reads them.
def test_positive_number_multiple_within_pinned_float_bounds(ctx_factory):
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[GenerationMode.POSITIVE])
    assert cover_schema(
        ctx, {"type": "number", "minimum": -5.151020255852562e16, "maximum": -5.151020255852562e16, "multipleOf": 2}
    ) == [-51510202558525616]


QUANTIFIERS_PAST_THE_BUFFER = pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "pattern": "^[a-z]{100000,200000}$"},
        {"type": "string", "pattern": "^(a{40000})?$"},
        {"type": "object", "patternProperties": {"^a{40000}$": {"type": "integer"}}},
        {"type": "string", "pattern": "^a{100000}$", "format": "date"},
    ],
    ids=["quantifier", "optional-group", "pattern-properties", "with-format"],
)


@QUANTIFIERS_PAST_THE_BUFFER
def test_positive_pattern_with_quantifier_past_the_buffer(positive_ctx, schema):
    assert_conform(cover_schema(positive_ctx, schema), schema)


@QUANTIFIERS_PAST_THE_BUFFER
def test_negative_pattern_with_quantifier_past_the_buffer(negative_ctx, schema):
    values = cover_schema(negative_ctx, schema)
    assert values
    assert_not_conform(values, schema)


# Past 2**53 the next multiple may have no exact float; as an integer it is exact.
def test_positive_number_multiples_past_float_precision_are_exact(positive_ctx):
    schema = {"type": "number", "multipleOf": 3, "minimum": 9996036847180748.0}
    assert cover_schema(positive_ctx, schema) == [9996036847180749, 9996036847180752, 2**63 + 1]


@pytest.mark.parametrize(
    ("branch", "scenario"),
    [
        ({"type": "array", "maxItems": 40}, CoverageScenario.ARRAY_ABOVE_MAX_ITEMS),
        ({"type": "integer", "multipleOf": 2}, CoverageScenario.NOT_MULTIPLE_OF),
    ],
    ids=["max-items", "multiple-of"],
)
def test_negative_shared_by_any_of_branches_is_emitted_once(negative_ctx, branch, scenario):
    assert len(scenario_values(negative_ctx, {"anyOf": [branch, branch]}, scenario)) == 1


def test_positive_string_with_min_length_above_max_length_emits_nothing(positive_ctx):
    assert cover_schema(positive_ctx, {"type": "string", "minLength": 1, "maxLength": 0}) == []


def test_negative_boolean_not_coercible_wire_value(ctx_factory):
    # Lenient parsers read 0/1/true/false as booleans, so those wire values are no type violations.
    negative_ctx = ctx_factory(location=ParameterLocation.QUERY, generation_modes=[GenerationMode.NEGATIVE])
    schema = {"type": "boolean", "default": False}
    values = scenario_values(negative_ctx, schema, CoverageScenario.INCORRECT_TYPE)

    coercible = {"0", "1", "true", "false"}
    rendered = {str(value).lower() for value in values}
    assert not (rendered & coercible), f"Boolean-coercible negatives generated: {values}"


def test_negative_format_serves_cached_value(negative_ctx):
    # Random strings rarely look like IPv4, so the filter accepts at once; the second call returns the cached value.
    schema = {"type": "string", "format": "ipv4"}
    assert (
        next(_negative_format(negative_ctx, schema, "ipv4")).value
        == next(_negative_format(negative_ctx, schema, "ipv4")).value
    )


def test_negative_format_serves_cached_unsatisfiable(negative_ctx):
    # Lowercase strings are valid hostnames, so the filter rejects every draw; the second call raises from the cache.
    schema = {"type": "string", "format": "hostname", "pattern": "^[a-z]+$"}
    with pytest.raises(Unsatisfiable):
        next(_negative_format(negative_ctx, schema, "hostname"))
    with pytest.raises(Unsatisfiable):
        next(_negative_format(negative_ctx, schema, "hostname"))


def test_multi_type_union_yields_numeric_branch(ctx_factory):
    # Numeric branch of a multi-type union must produce a numeric value, not a string drawn from a sibling branch.
    ctx = ctx_factory(
        generation_modes=[GenerationMode.POSITIVE],
        is_required=False,
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    values = cover_schema(ctx, {"type": ["string", "number", "null"]})
    assert any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values), values


def test_anyof_null_branch_filtered_when_allof_sibling_requires_object(ctx_factory):
    # A nullable-derived anyOf branch must not yield null beside an allOf `type: object`, even with nested bundled refs.
    root_schema = {
        "x-bundled": {
            "request": {
                "additionalProperties": True,
                "allOf": [{"$ref": "#/x-bundled/base"}, {"type": "object"}],
                "required": ["start_date"],
            },
            "base": {
                "anyOf": [
                    {
                        "additionalProperties": True,
                        "properties": {"start_date": {"$ref": "#/x-bundled/start"}},
                    },
                    {"type": "null"},
                ]
            },
            "start": {"type": "string"},
        }
    }
    ctx = ctx_factory(
        root_schema=root_schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE]
    )
    values = cover_schema(ctx, {"$ref": "#/x-bundled/request"})
    assert None not in values, values


def test_not_schema_flipped_values_respect_outer_type_with_bundled_refs(ctx_factory):
    # Flipped `not` violations must satisfy the outer `type`, even when nested bundled refs need the bundle to check it.
    root_schema = {"x-bundled": {"name": {"type": "string"}}}
    ctx = ctx_factory(
        root_schema=root_schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE]
    )
    schema = {
        "type": "object",
        "properties": {"name": {"$ref": "#/x-bundled/name"}},
        "not": {"type": "string"},
    }
    positives = [v.value for v in cover_schema_iter(ctx, schema) if v.generation_mode == GenerationMode.POSITIVE]
    non_objects = [v for v in positives if not isinstance(v, dict)]
    assert not non_objects, non_objects


def test_cover_schema_iter_does_not_mutate_root_schema(ctx_factory):
    # A self-recursive `allOf` `$ref` must not grow the shared root document until cloning hits its recursion limit.
    root_schema = {
        "components": {
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "child": {
                            "allOf": [
                                {"$ref": "#/components/schemas/Node"},
                                {"description": "child node"},
                            ]
                        }
                    },
                }
            }
        }
    }
    snapshot = deepclone(root_schema)
    ctx = ctx_factory(
        root_schema=root_schema,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    for _ in cover_schema_iter(ctx, {"$ref": "#/components/schemas/Node"}):
        pass
    assert root_schema == snapshot


@pytest.mark.parametrize("bound", [0, 0.1], ids=["min-zero", "min-rounds-up"])
def test_float_format_boundary_strictly_satisfies_bound(positive_ctx, bound):
    # The emitted boundary value must still satisfy the exclusive bound after a server narrows it to float32.
    schema = {"type": "number", "format": "float", "exclusiveMinimum": bound}
    values = cover_schema(positive_ctx, schema)
    assert values, schema
    for value in values:
        narrowed = to_float32(float(value))
        assert narrowed > bound, (value, narrowed)


@pytest.mark.parametrize(
    "schema",
    [
        {"allOf": [{"type": "string", "pattern": "^a"}, {"type": "string", "pattern": "b$"}]},
        {"allOf": [{"type": "string", "pattern": "^a"}, {"pattern": "b$"}, {"pattern": "c"}]},
    ],
    ids=["two-patterns", "three-patterns"],
)
def test_satisfiable_allof_without_a_flat_form_still_emits_positive_values(positive_ctx, schema):
    # Two `pattern`s have no single combined form, yet the schema must stay in coverage.
    values = cover_schema(positive_ctx, schema)
    assert values, schema
    validator = make_validator_for(schema)
    for value in values:
        assert validator.is_valid(value), value


@pytest.mark.parametrize(
    "schema",
    [
        {"if": {"type": "string"}, "else": {"type": "integer"}},
        {"if": {"enum": []}, "else": {"type": "string"}},
    ],
    ids=["else-type", "else-always"],
)
def test_positive_body_without_type_respects_a_conditional(ctx_factory, schema):
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = [generated.value for generated in cover_schema_iter(ctx, schema)]
    assert values
    assert [value for value in values if not validator.is_valid(value)] == []


def test_nested_all_of_without_a_flat_form_emits_a_conforming_value(positive_ctx):
    values = cover_schema(
        positive_ctx,
        {"allOf": [{"allOf": [{"type": "string", "pattern": "^a"}, {"pattern": "b$"}]}, {"type": "string"}]},
    )
    assert values and all(value.startswith("a") and value.endswith("b") for value in values), values


def test_all_of_patterns_no_string_matches_at_once_emits_nothing(positive_ctx):
    assert cover_schema(positive_ctx, {"allOf": [{"type": "string", "pattern": "^a"}, {"pattern": "^b"}]}) == []


# `integer` and `number` overlap, so a branch pair listing them still allows every integer.
@pytest.mark.parametrize(
    "branches",
    [
        [{"type": "integer"}, {"type": "number"}],
        [{"type": "integer"}, {"type": ["number", "string"]}],
    ],
    ids=["integer-number", "integer-number-union"],
)
def test_all_of_narrows_number_to_integer(positive_ctx, negative_ctx, branches):
    schema = {"allOf": branches}
    positive = cover_schema(positive_ctx, schema)
    assert positive
    assert_conform(positive, schema)
    negative = cover_schema(negative_ctx, schema)
    assert negative
    assert_not_conform(negative, schema)


# Under Draft 2020-12 keywords beside a branch `$ref` constrain it; dropping them emits values off the set.
def test_positive_all_of_ref_branch_keeps_sibling_keywords(ctx_factory):
    schema = {
        "allOf": [{"$ref": f"#/{BUNDLE_STORAGE_KEY}/A", "anyOf": [{"type": "null"}]}],
        BUNDLE_STORAGE_KEY: {"A": {"type": "boolean"}},
    }
    ctx = ctx_factory(
        root_schema=schema,
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator(schema)
    for value in cover_schema(ctx, schema):
        assert validator.is_valid(value), value


# Draft 4 ignores keywords beside `$ref`, so that branch accepts `null` too and `oneOf` rejects it.
def test_positive_one_of_ref_branch_sibling_keywords_checked_by_the_operation_draft(ctx_factory):
    schema = {
        "oneOf": [{"type": "null"}, {"$ref": f"#/{BUNDLE_STORAGE_KEY}/A", "anyOf": [{"type": "boolean"}]}],
        BUNDLE_STORAGE_KEY: {"A": {"type": "null"}},
    }
    ctx = ctx_factory(root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    validator = jsonschema_rs.Draft4Validator(schema)
    for value in cover_schema(ctx, schema):
        assert validator.is_valid(value), value


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "object", "properties": {"a": {"type": "string"}}, "allOf": {"a": 1}}, []),
        ({"allOf": {"type": "string"}}, []),
        ({"allOf": [{"enum": [1, 2]}, {"enum": 5}]}, [1, 2]),
    ],
    ids=["all-of-not-a-list", "all-of-a-single-key-dict", "enum-not-a-list"],
)
def test_malformed_all_of_covers_only_what_parses(positive_ctx, schema, expected):
    # Real documents contain these shapes; the walk keeps going instead of taking the run down.
    assert cover_schema(positive_ctx, schema) == expected


def test_negative_format_without_a_buildable_base(ctx_factory):
    # Without `format` the pattern has no Python form, so no violation is drawn, and widening past `not` adds none.
    schema = {"type": "string", "format": "date", "pattern": "\\p{Tibetan}", "not": {"maxLength": 2}}
    ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE], validator_cls=jsonschema_rs.Draft202012Validator)
    scenarios = {value.scenario for value in cover_schema_iter(ctx, schema)}
    assert CoverageScenario.INVALID_FORMAT not in scenarios, scenarios


def test_array_items_spec_hint_seeds_generated_array(positive_ctx):
    # Array elements draw from `items`-level spec hints.
    items = {"type": "object", "properties": {"id": {"type": "string"}}, "example": {"id": "X"}}
    assert positive_ctx.generate_from_schema({"type": "array", "items": items, "minItems": 1}) == [{"id": "X"}]


def test_spec_hint_recovers_after_dropping_readonly_stripped_keys(positive_ctx):
    # Examples containing `readOnly` keys (forbidden in request schemas) must still seed generation after dropping them.
    schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "ro": {"not": {}}},
        "example": {"id": "X", "ro": "v"},
    }
    assert positive_ctx.generate_from_schema(schema) == {"id": "X"}


def test_closing_generator_after_module_globals_are_cleared(positive_ctx, monkeypatch):
    # Interpreter finalization nulls module globals before suspended generators are closed.
    generator = cover_schema_iter(positive_ctx, {"type": "string"})
    next(generator)
    monkeypatch.setattr(_schema, "jsonschema_rs", None)

    generator.close()


def test_closing_reference_generator_after_module_globals_are_cleared(ctx_factory, monkeypatch):
    # Interpreter finalization nulls module globals before suspended generators are closed.
    ctx = ctx_factory(
        generation_modes=[GenerationMode.POSITIVE],
        root_schema={"definitions": {"Item": {"type": "string"}}},
    )
    generator = cover_schema_iter(ctx, {"$ref": "#/definitions/Item"})
    next(generator)
    monkeypatch.setattr(_schema, "RefResolutionError", None)

    generator.close()


def test_suspended_walk_leaves_other_walks_unchanged(ctx_factory):
    schema = {"$ref": "#/definitions/Node"}
    # Interpreters without reference counting leave an abandoned walk suspended until garbage collection.
    ctx = ctx_factory(
        generation_modes=[GenerationMode.POSITIVE],
        root_schema={
            "definitions": {"Node": {"type": "object", "properties": {"child": {"$ref": "#/definitions/Node"}}}}
        },
    )
    expected = cover_schema(ctx, schema)
    suspended = cover_schema_iter(ctx, schema)
    next(suspended)

    assert cover_schema(ctx, schema) == expected


def test_repeated_object_elements_are_independent(positive_ctx):
    # Each index has to hold its own object, or editing one request field edits every other.
    size = MAX_DRAWN_ARRAY_ITEMS * 4
    schema = {
        "type": "array",
        "items": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        "maxItems": size,
    }

    arrays = [value.value for value in cover_schema_iter(positive_ctx, schema) if len(value.value) >= 2]

    assert arrays
    for array in arrays:
        array[0]["name"] = "edited"
        assert array[1]["name"] != "edited", array[:2]


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "array", "contains": {"const": 1}, "minContains": 2}, [[1, 1], [1, 1, None]]),
        ({"type": "array", "contains": {"const": 1}}, [[1]]),
        (
            {"type": "array", "uniqueItems": True, "maxItems": 2, "items": {"enum": ["a", "b", "c"]}},
            [["a"], [], ["a", "b"], ["b"], ["c"]],
        ),
        (
            {"type": "array", "prefixItems": [{"const": "a"}], "items": {"type": "boolean"}, "maxItems": 2},
            [["a", True], [], ["a", False], ["a"]],
        ),
    ],
    ids=["min-contains", "contains", "unique-enum", "prefix-items"],
)
def test_positive_array_values(ctx_factory, schema, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert cover_schema(ctx, schema) == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {
                "type": "object",
                "properties": {"a": {"type": "null"}, "b": {"type": "null"}, "c": {"type": "null"}},
                "minProperties": 1,
            },
            [{"a": None, "b": None, "c": None}, {"a": None}, {"b": None}, {"c": None}, {"a": None, "b": None}],
        ),
        (
            {
                "type": "object",
                "properties": {"b": {"type": "boolean"}, "a": {"type": "boolean"}},
                "required": ["a"],
                "maxProperties": 1,
            },
            [{"a": False}, {"a": True}],
        ),
        (
            {
                "type": "object",
                "properties": {"b": {"type": "boolean"}, "a": {"type": "boolean"}},
                "propertyNames": {"pattern": "^a$"},
            },
            [{}, {"a": True}, {"a": False}],
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "array", "items": {"type": "integer", "enum": ["x"]}}},
                "required": ["a"],
            },
            [{"a": []}],
        ),
    ],
    ids=["min-properties", "max-properties", "property-names", "array-without-valid-items"],
)
def test_positive_object_values(ctx_factory, schema, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert cover_schema(ctx, schema) == expected


# A property's hints seed the object template only when they satisfy the property's own format.
@pytest.mark.parametrize(
    ("property_schema", "expected"),
    [
        ({"type": "string", "example": "ex", "default": "d"}, "ex"),
        ({"type": "string", "format": "date", "default": "nope", "examples": ["bad", "2020-01-02"]}, "2020-01-02"),
        ({"type": "string", "format": "date", "default": "nope"}, "2000-01-01"),
        ({"type": "string", "format": "date", "examples": ["nope"]}, "2000-01-01"),
        ({"properties": {"b": {"type": "integer"}, "c": {"not": {}}}}, {"b": 0}),
    ],
    ids=["example", "valid-example-among-invalid", "invalid-default", "invalid-examples", "implied-object"],
)
def test_positive_object_template_from_property_hints(ctx_factory, property_schema, expected):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    schema = {"type": "object", "properties": {"a": property_schema}, "required": ["a"]}
    assert next(cover_schema_iter(ctx, schema)).value == {"a": expected}


# Draft 4 reads `1.0` as a number; a spec-provided value is still checked by the operation's draft.
def test_positive_spec_values_are_checked_by_the_operation_draft(positive_ctx):
    schema = {"type": "integer", "example": 1.0}
    validator = jsonschema_rs.Draft4Validator(schema)
    values = cover_schema(positive_ctx, schema)
    assert values
    for value in values:
        validator.validate(value)


@pytest.mark.parametrize(
    "name",
    ["plain", "not"],
)
def test_positive_object_keeps_properties_named_like_keywords(ctx_factory, name):
    inner = {"type": "object", "properties": {name: {"type": "string"}, "other": {"type": "string"}}}
    schema = {"type": "object", "properties": {"nested": inner}}
    context = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    assert next(cover_schema_iter(context, schema)).value == {"nested": {name: "", "other": ""}}


# A branch is covered merged with the keywords and combinators beside it; the node yields what the merge yields.
@pytest.mark.parametrize(
    ("schema", "merged"),
    [
        ({"oneOf": [{"type": "null"}, {"type": "boolean"}], "allOf": [{"type": "null"}]}, {"type": "null"}),
        (
            {"type": "integer", "minimum": 5, "anyOf": [{"type": "string"}, {"multipleOf": 3}]},
            {"type": "integer", "minimum": 5, "multipleOf": 3},
        ),
        ({"allOf": [{"type": "array", "items": {"type": "string"}}], "anyOf": [{"type": "null"}]}, {"not": {}}),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string", "pattern": "^[a-z]+$", "anyOf": [{"type": "null"}]}},
            },
            {"type": "object", "properties": {"a": {"not": {}}}},
        ),
    ],
    ids=["oneOf-beside-allOf", "type-beside-anyOf", "allOf-beside-anyOf", "nested-pattern-beside-anyOf"],
)
def test_positive_branch_values_satisfy_their_siblings(positive_ctx, schema, merged):
    assert cover_schema(positive_ctx, schema) == cover_schema(positive_ctx, merged)


# Draft 4 reads 0.0 as a non-integer, so a `not integer` branch matches it too; exclusivity holds in every draft.
def test_positive_one_of_exclusivity_checked_by_the_operation_draft(positive_ctx):
    schema = {"oneOf": [{"not": {"type": "integer"}}, {"type": "number", "example": None, "default": None}]}
    validator = jsonschema_rs.Draft4Validator(schema)
    values = cover_schema(positive_ctx, schema)
    assert values
    for value in values:
        assert validator.is_valid(value), value


REF_WITH_SIBLINGS = {
    "$ref": "#/x-bundled/base",
    "properties": {"extra": {"type": "integer"}},
    "required": ["extra"],
}
REF_TARGET_BUNDLE = {"base": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {**REF_WITH_SIBLINGS, "x-bundled": REF_TARGET_BUNDLE},
            [{"name": "", "extra": 0}, {"name": OVERSIZED, "extra": 0}, {"name": "", "extra": 2**63}],
        ),
        (
            {"oneOf": [REF_WITH_SIBLINGS, {"type": "string"}], "x-bundled": REF_TARGET_BUNDLE},
            [{"name": "", "extra": 0}, {"name": OVERSIZED, "extra": 0}, {"name": "", "extra": 2**63}, "", OVERSIZED],
        ),
    ],
    ids=["bare", "inside-branch"],
)
def test_ref_sibling_properties_and_required_merge_into_the_target(ctx_factory, schema, expected):
    ctx = ctx_factory(root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    assert cover_schema(ctx, schema) == expected


# JSON tells `false` and `0` apart where Python does not, while `1` and `1.0` are the same number.
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"const": False, "anyOf": [{"const": 0}]}, []),
        ({"enum": [0, 1, "x"], "anyOf": [{"enum": [False, True, "x"]}]}, ["x"]),
    ],
    ids=["bool-vs-number", "enum-overlap"],
)
def test_positive_allowed_values_intersect_as_json(positive_ctx, schema, expected):
    assert cover_schema(positive_ctx, schema) == expected


# A `multipleOf` violation is a number; a `pattern` beside an open type must not turn it into a string.
def test_negative_multiple_of_stays_numeric_beside_pattern(ctx_factory):
    negative_ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    schema = {"type": ["number", "string"], "multipleOf": 1.0, "pattern": ""}
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = scenario_values(negative_ctx, schema, CoverageScenario.NOT_MULTIPLE_OF)
    assert values
    for value in values:
        assert not validator.is_valid(value), value


# Under Draft 2020-12 the first positions belong to `prefixItems`; `items` values must not land there.
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"items": {}, "prefixItems": [False]}, [[]]),
        (
            {"type": "array", "items": {"type": "integer"}, "prefixItems": [{"type": "string"}]},
            [["", 0], [], ["", 2**63]],
        ),
    ],
    ids=["forbidden-first", "typed-first"],
)
def test_positive_array_items_covering_respects_prefix_items(ctx_factory, schema, expected):
    ctx = ctx_factory(
        root_schema=schema,
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert cover_schema(ctx, schema) == expected


# Merged property halves conflict and one half requires a name, so the property itself accepts no object.
def test_positive_all_of_merged_property_keeps_nested_required(ctx_factory):
    schema = {
        "allOf": [
            {
                "type": "object",
                "properties": {"c": {"type": "object", "properties": {"a": {"type": "null"}}, "required": ["a"]}},
            },
            {"type": "object", "properties": {"c": {"type": "object", "properties": {"a": {"type": "boolean"}}}}},
        ]
    }
    ctx = ctx_factory(root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    assert cover_schema(ctx, schema) == [{}]


# Registry churn past the pin bound frees old ids; values keyed with their tokens must not survive.
def test_generation_session_bounds_pins_and_drops_dependent_values():
    session = GenerationSession()
    registries = [object() for _ in range(MAX_PINNED_REGISTRIES + 1)]
    first_token = session.token_for(registries[0])
    session.values[("k", first_token)] = "cached"
    for registry in registries[1:]:
        session.token_for(registry)
    assert len(session._pinned) == MAX_PINNED_REGISTRIES
    assert session.values.get(("k", first_token)) is MISSING
    newest_token = session.token_for(registries[-1])
    session.values[("k", newest_token)] = "cached"
    assert session.token_for(registries[-1]) == newest_token
    assert session.values.get(("k", newest_token)) == "cached"


# An array item must keep the names its schema requires, declared under `properties` or not.
def test_positive_array_items_covering_keeps_item_required(ctx_factory):
    schema = {
        "type": "array",
        "items": {"type": "object", "properties": {"a": {"type": "null"}}, "required": ["b"]},
        "minItems": 1,
    }
    ctx = ctx_factory(root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    assert cover_schema(ctx, schema) == [[{"b": None}], [{"b": None}, {"b": None}], [{"a": None, "b": None}]]


@pytest.mark.parametrize("sibling", [{}, {"not": {"required": ["missing"]}}], ids=["no-sibling", "sibling-not"])
def test_positive_one_of_branch_fully_included_in_sibling_covers_its_property_as_negative(ctx_factory, sibling):
    # `TokenRequest` accepts every `mac` value, so `mac` never wins `oneOf`; its own `type` still deserves coverage.
    schema = {
        "oneOf": [
            {"$ref": "#/x-bundled/TokenRequest"},
            {
                "allOf": [
                    {"$ref": "#/x-bundled/TokenRequest"},
                    {"type": "object", "properties": {"mac": {"type": "string"}}, "required": ["mac"]},
                ]
            },
        ],
        **sibling,
        "x-bundled": {
            "TokenRequest": {"type": "object", "properties": {"keyName": {"type": "string"}}, "required": ["keyName"]},
        },
    }
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE, GenerationMode.NEGATIVE],
        root_schema=schema,
    )
    validator = jsonschema_rs.Draft4Validator(schema)
    values = list(cover_schema_iter(ctx, schema))
    mac_string = next(
        (value for value in values if isinstance(value.value, dict) and isinstance(value.value.get("mac"), str)), None
    )
    assert mac_string is not None, values
    assert mac_string.generation_mode == GenerationMode.NEGATIVE
    assert not validator.is_valid(mac_string.value)


def test_body_negative_accepted_as_an_integer_by_a_newer_draft_is_dropped(ctx_factory):
    schema = {"type": "integer"}
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE], root_schema=schema)
    generated = CoverageValue.with_negative(
        2.0,
        scenario=CoverageScenario.INCORRECT_TYPE,
        description="Incorrect type",
        location="body",
    )

    assert list(_schema.drop_negatives_any_draft_accepts(ctx, schema, iter([generated]))) == []


def test_body_binary_negative_reaching_a_validator_is_kept(ctx_factory):
    schema = {
        "type": "object",
        "properties": {"file": {"type": "string", "format": "binary"}},
        "required": ["file"],
    }
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE], root_schema=schema)
    generated = CoverageValue.with_negative(
        {"file": b"content"},
        scenario=CoverageScenario.INCORRECT_TYPE,
        description="Incorrect type",
        location="body",
    )

    assert [value.value for value in _schema.drop_negatives_any_draft_accepts(ctx, schema, iter([generated]))] == [
        {"file": b"content"}
    ]


# A value beyond a negated large `maxItems` needs more elements than one draw holds.
def test_positive_array_beyond_a_negated_large_max_items(positive_ctx):
    schema = {"type": "array", "not": {"maxItems": 8000}}
    values = cover_schema(positive_ctx, schema)
    assert values, schema
    assert_conform(values, schema)


UNIQUE_ARRAY_ITEMS = [
    {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
        "required": ["id", "name"],
    },
    {},
]


# Distinct elements past what one draw holds have to come from more than one draw.
@pytest.mark.parametrize("items", UNIQUE_ARRAY_ITEMS, ids=["object", "any"])
def test_positive_unique_array_with_a_large_min_items(ctx_factory, items):
    schema = {"type": "array", "items": items, "uniqueItems": True, "minItems": 500}
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    values = cover_schema(ctx, schema)
    assert values, schema
    assert_conform(values, schema)


def test_distinct_array_with_an_uncacheable_annotation(ctx_factory):
    schema = {
        "type": "array",
        "items": {"type": "integer"},
        "examples": [b"not-json"],
        "uniqueItems": True,
        "minItems": 65,
    }
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])

    values = ctx._distinct_array(schema, 65)

    assert (len(values), len(set(values))) == (65, 65)


@pytest.mark.parametrize("items", UNIQUE_ARRAY_ITEMS, ids=["object", "any"])
def test_negative_unique_array_one_short_of_a_large_min_items(ctx_factory, items):
    schema = {"type": "array", "items": items, "uniqueItems": True, "minItems": 500}
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    without_min_items = jsonschema_rs.Draft7Validator({**schema, "minItems": 0})
    below = [
        generated.value
        for generated in cover_schema_iter(ctx, schema)
        if generated.scenario == CoverageScenario.ARRAY_BELOW_MIN_ITEMS
    ]
    assert [(len(value), without_min_items.is_valid(value)) for value in below] == [(499, True)]


# An element drawn for one position may land at another, where `prefixItems` asks for something else.
def test_positive_array_with_a_large_min_items_keeps_prefix_items(ctx_factory):
    schema = {
        "type": "array",
        "prefixItems": [{"type": "string"}],
        "items": {"type": "integer"},
        "uniqueItems": True,
        "minItems": 100,
    }
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert values, schema
    assert [value[:2] for value in values if not validator.is_valid(value)] == []


# Names made up to reach a large `minProperties` are still checked against keywords about the whole object.
@pytest.mark.parametrize(
    ("extra", "satisfiable"),
    [
        ({"unevaluatedProperties": {"type": "integer"}}, True),
        ({"if": {"minProperties": 100}, "then": {"additionalProperties": {"type": "integer"}}}, True),
        ({"properties": {"a": {"type": "string"}}, "unevaluatedProperties": False}, False),
    ],
    ids=["unevaluated-schema", "if-then", "unevaluated-false"],
)
def test_positive_object_with_a_large_min_properties_keeps_whole_object_keywords(ctx_factory, extra, satisfiable):
    schema = {"type": "object", "minProperties": 100, **extra}
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert (bool(values), [len(value) for value in values if not validator.is_valid(value)]) == (satisfiable, [])


@pytest.mark.parametrize(
    ("extra", "satisfiable"),
    [
        ({"unevaluatedProperties": {"type": "integer"}}, True),
        ({"unevaluatedProperties": False}, False),
    ],
    ids=["schema", "false"],
)
def test_required_undeclared_property_beside_unevaluated_properties(ctx_factory, extra, satisfiable):
    schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["id"], **extra}
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert (bool(values), [value for value in values if not validator.is_valid(value)]) == (satisfiable, [])


@pytest.mark.parametrize(
    ("target", "siblings", "wrap"),
    [
        (
            {"type": "object", "properties": {"id": {"type": "string"}}},
            {"properties": {"name": {"type": "string"}}, "required": ["id"], "unevaluatedProperties": False},
            lambda schema: schema,
        ),
        (
            {"type": "array", "prefixItems": [{"type": "string"}], "minItems": 1},
            {"unevaluatedItems": False},
            lambda schema: schema,
        ),
        (
            {"type": "array", "prefixItems": [{"type": "string"}], "minItems": 1},
            {"unevaluatedItems": False},
            lambda schema: {"type": "object", "properties": {"item": schema}, "required": ["item"]},
        ),
        (
            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            {"unevaluatedProperties": False},
            lambda schema: {"allOf": [{"minProperties": 1}, schema]},
        ),
        (
            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            {"unevaluatedProperties": False},
            lambda schema: {"type": "object", "properties": {"item": {"allOf": [schema]}}, "required": ["item"]},
        ),
    ],
    ids=[
        "required-beside-reference",
        "items",
        "items-in-property",
        "in-all-of-with-other-branch",
        "in-all-of-in-property",
    ],
)
def test_unevaluated_keywords_beside_reference_see_its_target(ctx_factory, target, siblings, wrap):
    schema = wrap({"$ref": "#/$defs/Item", **siblings})
    root_schema = {**schema, "$defs": {"Item": target}}
    validator = jsonschema_rs.Draft202012Validator(root_schema)
    for mode in GenerationMode:
        ctx = ctx_factory(
            location=ParameterLocation.BODY,
            generation_modes=[mode],
            validator_cls=jsonschema_rs.Draft202012Validator,
            root_schema=root_schema,
        )
        values = cover_schema(ctx, schema)
        assert {validator.is_valid(value) for value in values} == {mode == GenerationMode.POSITIVE}


@pytest.mark.parametrize("extra", [{}, {"description": "Item"}], ids=["bare", "annotated"])
def test_all_of_with_one_branch_covers_the_same_values_as_the_branch(ctx_factory, extra):
    branch = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
        "required": ["id"],
        "unevaluatedProperties": False,
    }
    alone, wrapped = [
        cover_schema(
            ctx_factory(
                location=ParameterLocation.BODY,
                generation_modes=[GenerationMode.POSITIVE],
                validator_cls=jsonschema_rs.Draft202012Validator,
            ),
            schema,
        )
        for schema in (branch, {"allOf": [branch], **extra})
    ]
    assert wrapped == alone


# 80 strings match the pattern, so batches of 64 fill up but no draw ever reaches `minItems` of 100.
def test_unique_array_min_items_past_its_item_domain_is_unsatisfiable(ctx_factory):
    schema = {
        "type": "array",
        "items": {"type": "string", "pattern": "^[a-h][0-9]$"},
        "uniqueItems": True,
        "minItems": 100,
    }
    ctx = ctx_factory(location=ParameterLocation.BODY, validator_cls=jsonschema_rs.Draft202012Validator)
    with pytest.raises(Unsatisfiable):
        ctx._distinct_array(schema, 100)


# Branches pin the same property to incompatible schemas; values must leave that property out.
def test_all_of_merges_conflicting_property_schemas(ctx_factory):
    schema = {
        "allOf": [
            {"type": "object", "properties": {"a": {"type": "boolean"}}},
            {"type": "object", "properties": {"a": {"const": None}}},
        ]
    }
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[GenerationMode.POSITIVE])
    values = cover_schema(ctx, schema)
    assert values, schema
    assert_conform(values, schema)


# A combinator beside a large `minItems` can still narrow the elements, so the array is checked against it.
def test_negative_unique_array_one_short_of_a_large_min_items_beside_a_combinator(ctx_factory):
    schema = {"type": "array", "minItems": 500, "uniqueItems": True, "oneOf": [{}]}
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    without_min_items = jsonschema_rs.Draft4Validator({**schema, "minItems": 0})
    below = [
        generated.value
        for generated in cover_schema_iter(ctx, schema)
        if generated.scenario == CoverageScenario.ARRAY_BELOW_MIN_ITEMS
    ]
    assert [(len(value), without_min_items.is_valid(value)) for value in below] == [(499, True)]
