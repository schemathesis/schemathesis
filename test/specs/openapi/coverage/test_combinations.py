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

from schemathesis.core import MAX_GENERATED_PATTERN_MATCH_LENGTH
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
    _cover_positive_for_type,
    _negative_format,
    _positive_number,
    _positive_string,
    cover_schema_iter,
)
from test.specs.openapi.coverage.helpers import scenario_values
from test.utils import to_float32

OVERSIZED = "a" * OVERSIZED_STRING_LENGTH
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
        ({}, [None, True, False, "", 0, 2**63, [None, None], {}]),
        (False, []),
        ({"type": "null"}, [None]),
        ({"type": "boolean"}, [True, False]),
        ({"type": ["boolean", "null"]}, [True, False, None]),
        ({"enum": [1, 2]}, [1, 2]),
        ({"const": 42}, [42]),
        ({"not": {}}, []),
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
        (True, []),
        ({}, []),
        ({"type": "null"}, [0, 0.5, "true", "AAA"]),
        # Lenient query/path parsers read 0/1 as booleans, so the numeric negatives are non-coercible values.
        ({"type": "boolean"}, [2, 0.5, "null", "AAA", ["null", "null"]]),
        ({"type": ["boolean", "null"]}, [2, 0.5, "AAA"]),
        # Canonicalization drops `type` beside `enum`; type violations come from the values, and the two "AAA" dedupe.
        ({"enum": [1, 2]}, ["AAA", 0.5, "true", "null", ["null", "null"]]),
        ({"enum": [1, 2, {}]}, ["AAA", 0.5, "true", "null", ["null", "null"]]),
        ({"enum": ["a", "b"]}, ["AAA", 0, 0.5, "true", "null", ["null", "null"]]),
        # Enum entries outside the declared type are negatives; integers fit `number`, "true" reads as a boolean.
        (
            {"type": "number", "enum": [2.5, 1, "a", True]},
            ["true", "null", "AAA", ["null", "null"], "", -58800, "a", True],
        ),
        ({"type": "boolean", "enum": ["true", True, "x"]}, [2, 0.5, "null", "AAA", ["null", "null"], -58800, "x"]),
        ({"multipleOf": 2}, lambda x: x % 2 != 0),
        ({"format": "date-time"}, [AnyString()]),
        ({"format": "hostname"}, [AnyString()]),
        # Unknown formats have no validation semantics, so no negative cases can be generated
        ({"format": "unknown"}, []),
        ({"uniqueItems": True}, [["null", "null"]]),
        ({"maximum": 5}, [6]),
        ({"minimum": 5}, [4]),
        ({"exclusiveMinimum": 5}, [5]),
        ({"exclusiveMaximum": 5}, [5]),
        ({"minimum": 5, "exclusiveMinimum": True}, [5]),
        ({"maximum": 10, "exclusiveMaximum": True}, [10]),
        ({"required": ["a"]}, [{}]),
        ({"not": {}}, [None, True, False, "", 0, 2**63, [None, None], {}]),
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
        (("application", "xml"), {"type": ["object", "null"]}, [0, 0.5, True, [None, None]]),
        (("application", "xml"), {"type": ["object", "string"]}, []),
        (("application", "octet-stream"), {"type": "string", "format": "binary"}, []),
        (("application", "octet-stream"), {"type": "string", "format": "byte"}, []),
        (("application", "octet-stream"), {"type": "string"}, [0, False, None, [None, None], {}]),
        (("application", "json"), {"type": "string", "format": "binary"}, [0, False, None, [None, None], {}]),
    ],
    ids=["nullable-sibling", "xml-nullable", "xml-string", "binary", "byte", "octet-string", "json-binary"],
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
        (
            ("multipart", "form-data"),
            [
                {"a": "0", "b": 0.0},
                *({"a": "00", "b": value} for value in (True, None, "AAA", [None, None], {}, 6)),
                {"b": 0.0},
                {"a": "00"},
            ],
        ),
    ],
    ids=["xml", "urlencoded", "multipart"],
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
        ({"type": "integer", "enum": [1.0, 2]}, jsonschema_rs.Draft202012Validator, []),
        ({"type": "integer", "const": 3.0}, jsonschema_rs.Draft202012Validator, []),
        ({"type": "string", "enum": ["a", 1.0]}, jsonschema_rs.Draft202012Validator, [1.0]),
    ],
    ids=["enum-draft4", "enum-draft2020-12", "const-draft2020-12", "string-draft2020-12"],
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


@pytest.mark.parametrize(
    "schema",
    [
        # `default: null` loads as `None` and must go through the `null` branch instead of reading as absent.
        {"type": ["string", "null"], "default": None},
        {"type": ["integer", "null"], "example": None},
    ],
)
def test_positive_null_default_or_example_round_trips(positive_ctx, schema):
    covered = cover_schema(positive_ctx, schema)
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


@pytest.mark.parametrize(
    "location",
    [ParameterLocation.QUERY, ParameterLocation.HEADER, ParameterLocation.BODY],
    ids=["query", "header", "body"],
)
def test_negative_type_string_for_integer_is_non_empty(ctx_factory, location):
    # A blank value may read as absent, so the string-type negative must contain text of its own.
    ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE], location=location)
    values = cover_schema(ctx, {"type": "integer", "format": "int32"})
    assert "AAA" in values, f"{location}: no non-empty string-type negative; got {values!r}"


@pytest.mark.parametrize("location", [ParameterLocation.QUERY, ParameterLocation.BODY], ids=["query", "body"])
@pytest.mark.parametrize("allow_extra_parameters", [True, False])
def test_unexpected_parameters_control(ctx_factory, location, allow_extra_parameters):
    schema = {
        "type": "object",
        "properties": {"token": {"type": "string"}},
        "required": ["token"],
        "additionalProperties": False,
    }
    ctx = ctx_factory(
        location=location,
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
        ({"type": "string", "example": "test", "default": "another"}, {4, 7}),
        ({"type": "string", "default": "test"}, {4}),
        ({"type": "string", "examples": ["A", "BB"]}, {1, 2}),
        ({"type": "string", "minLength": 0}, {0}),
        ({"type": "string", "pattern": "^[\\w\\W]+$"}, {1}),
        ({"type": "string", "minLength": 5}, {5, 6}),
        ({"type": "string", "maxLength": 10}, {9, 10}),
        ({"type": "string", "minLength": 5, "maxLength": 10}, {5, 6, 9, 10}),
        ({"type": "string", "minLength": 5, "maxLength": 6}, {5, 6}),
        ({"type": "string", "minLength": 5, "maxLength": 5}, {5}),
        ({"type": "string", "maxLength": 0}, {0}),
        ({"type": "string", "minLength": 0, "maxLength": 512, "pattern": r"^[\w\W]+$"}, {1}),
        # A nullable string's union type must not let generation pick null and skip both length variants.
        ({"type": ["string", "null"], "maxLength": 10}, {9, 10}),
        ({"type": ["string", "null"], "minLength": 5, "maxLength": 10}, {5, 6, 9, 10}),
        # Falsy `default`/`example` are still set: empty string must be exercised.
        ({"type": "string", "default": ""}, {0}),
        ({"type": "string", "example": ""}, {0}),
        # Falsy `default` alongside truthy `examples`: both must be emitted.
        ({"type": "string", "default": "", "examples": ["a"]}, {0, 1}),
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


# An empty XML element reads back as null, so positive XML strings start at one character.
def test_positive_xml_string_is_never_empty(ctx_factory):
    ctx = ctx_factory(
        location=ParameterLocation.BODY, media_type=("application", "xml"), generation_modes=[GenerationMode.POSITIVE]
    )
    assert cover_schema(ctx, {"type": "string", "maxLength": 3}) == ["0", "00", "000"]


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        # Too permissive: every value is stringified anyway.
        ({"type": "string"}, []),
        ({"type": "string", "minLength": 5}, [0, 0.5, "true", "null", ["null", "null"], "0000"]),
        ({"type": "string", "maxLength": 10}, ["00000000000"]),
        (
            {"type": "string", "minLength": 5, "maxLength": 10},
            [0, 0.5, "true", "null", ["null", "null"], "0000", "00000000000"],
        ),
        (
            {"type": "string", "pattern": "^[0-9]", "minLength": 1},
            ["true", "null", ["null", "null"], AnyString(), ""],
        ),
        ({"type": "string", "pattern": "^[0-9]"}, ["true", "null", ["null", "null"], AnyString()]),
        ({"type": "string", "format": "date-time"}, [0, 0.5, "true", "null", ["null", "null"], ""]),
        (
            {"type": "string", "minLength": 3, "enum": ["abc", "defg"]},
            [0, 0.5, "true", "null", ["null", "null"], "00", "AAA"],
        ),
        ({"type": "string", "minLength": 3, "const": "abc"}, [0, "00"]),
        (
            {"type": "string", "maxLength": 3, "enum": ["abc", "ab"]},
            [0, 0.5, "true", "null", ["null", "null"], "0000", "AAA"],
        ),
        ({"type": "string", "maxLength": 3, "const": "abc"}, ["true", "null", ["null", "null"], "0000"]),
        ({"type": "integer", "maxLength": 3}, [0.5, "true", "null", "AAA", ["null", "null"], ""]),
        (
            {"type": "string", "pattern": "^a+$", "minLength": 3, "maxLength": 3},
            [0, 0.5, "true", "null", ["null", "null"], "000", "aa", "aaaa"],
        ),
        ({"type": "string", "pattern": "^a+$", "maxLength": 0}, [0, 0.5, "true", "null", ["null", "null"], "", "a"]),
        (
            {"type": "string", "format": "uuid", "pattern": f"^{UUID_PATTERN}$"},
            [0, 0.5, "true", "null", ["null", "null"], ""],
        ),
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
        ({"type": "array", "maxItems": 2}, [None, None, None]),
        ({"type": "array", "maxItems": 2, "items": {"type": "integer", "minimum": 5}}, [5, 5, 5]),
        ({"type": "array", "maxItems": 2, "uniqueItems": True, "items": {"type": "integer"}}, [0, 1, -1]),
        ({"type": "array", "maxItems": 2, "contains": {"const": 7}}, [7, None, None]),
        (
            {"type": "array", "maxItems": 2, "prefixItems": [{"const": "a"}], "items": {"type": "integer"}},
            ["a", 0, 0],
        ),
        ({"type": "array", "maxItems": 20}, [None] * 21),
        ({"type": "array", "maxItems": 20, "items": {"type": "boolean"}}, ([True, 0, False, None] * 6)[:21]),
    ],
    ids=["no-items", "items", "unique", "contains", "prefix-items", "large", "large-items"],
)
def test_negative_max_items_values(ctx_factory, schema, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert scenario_values(ctx, schema, CoverageScenario.ARRAY_ABOVE_MAX_ITEMS) == [expected]


@pytest.mark.parametrize(
    ("location", "schema", "expected"),
    [
        (ParameterLocation.BODY, {"minItems": 3}, [[None, None]]),
        (ParameterLocation.BODY, {"type": "array", "minItems": 3, "maxItems": 6}, [[None, None]]),
        *(
            (
                ParameterLocation.BODY,
                {"type": "array", "minItems": 3, "items": {"type": "integer"}, key: value},
                [[0, 0]],
            )
            for key, value in (("example", [1, 2, 3]), ("examples", [[1, 2, 3]]), ("default", [1, 2, 3]))
        ),
        (ParameterLocation.PATH, {"type": "array", "minItems": 1}, []),
    ],
    ids=["untyped", "bounded", "example", "examples", "default", "empty-path"],
)
def test_negative_min_items_values(ctx_factory, location, schema, expected):
    ctx = ctx_factory(location=location, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, schema, CoverageScenario.ARRAY_BELOW_MIN_ITEMS) == expected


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
            {"type": ["boolean", "string"], "minLength": 2},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            ["A"],
        ),
        (
            ParameterLocation.PATH,
            {"type": ["boolean", "string"], "maxLength": 0},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["A"],
        ),
        (
            ParameterLocation.HEADER,
            {"type": ["boolean", "string"], "maxLength": 0},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["A"],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["integer", "string"], "maxLength": 0},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["A"],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["integer", "string"], "minLength": 4},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            ["AAA"],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["boolean", "string"], "maxLength": 0, "pattern": "^[0-9]+$"},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["6"],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["boolean", "string"], "maxLength": 0, "pattern": "^[01]$"},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            [],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["boolean", "string"], "maxLength": 2},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["000"],
        ),
        (
            ParameterLocation.QUERY,
            {"maxLength": 3},
            CoverageScenario.STRING_ABOVE_MAX_LENGTH,
            ["AAAA"],
        ),
        (
            ParameterLocation.QUERY,
            {"minLength": 5},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            ["AAAA"],
        ),
        (
            ParameterLocation.HEADER,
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
        (
            ParameterLocation.COOKIE,
            {"type": ["string", "null"], "minLength": 1},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            [],
        ),
        (
            ParameterLocation.QUERY,
            {"type": ["string", "null"], "minLength": 1},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            [],
        ),
        (
            ParameterLocation.HEADER,
            {"type": ["string", "null"], "minLength": 2},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            ["0"],
        ),
        (
            ParameterLocation.HEADER,
            {"type": "string", "minLength": 1},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            [""],
        ),
        (
            ParameterLocation.COOKIE,
            {"type": ["integer", "string"], "minLength": 1},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            [""],
        ),
        (
            ParameterLocation.BODY,
            {"type": ["string", "null"], "minLength": 1},
            CoverageScenario.STRING_BELOW_MIN_LENGTH,
            [""],
        ),
    ],
    ids=[
        "query-boolean-max-length",
        "query-boolean-min-length",
        "path-boolean-max-length",
        "header-boolean-max-length",
        "query-integer-max-length",
        "query-integer-min-length",
        "query-boolean-digit-pattern",
        "query-boolean-only-boolean-texts",
        "query-boolean-text-not-a-boolean",
        "query-untyped-max-length",
        "query-untyped-min-length",
        "header-untyped-max-length",
        "header-nullable-blank",
        "cookie-nullable-blank",
        "query-nullable-blank",
        "header-nullable-min-length",
        "header-string-blank",
        "cookie-integer-blank",
        "body-nullable-blank",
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
            ParameterLocation.QUERY,
            {"type": ["boolean", "string"], "pattern": "^[a-z]+$", "minLength": 1},
            CoverageScenario.INVALID_PATTERN,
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
        "query-boolean-pattern",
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


@pytest.mark.parametrize(
    ("location", "schema", "expected"),
    [
        (ParameterLocation.QUERY, {"type": "string", "not": {"type": "null"}}, []),
        (ParameterLocation.QUERY, {"type": "string", "not": {"type": "boolean"}}, []),
        (ParameterLocation.QUERY, {"not": {"type": ["boolean", "null"]}}, []),
        (ParameterLocation.HEADER, {"type": "string", "not": {"type": "boolean"}}, []),
        (ParameterLocation.PATH, {"type": "string", "not": {"type": "boolean"}}, []),
        (ParameterLocation.QUERY, {"type": "string", "not": {"type": "integer"}}, []),
        (ParameterLocation.QUERY, {"type": "string", "not": {"enum": ["a"]}}, ["a"]),
        (ParameterLocation.BODY, {"type": "string", "not": {"type": "boolean"}}, [True, False]),
    ],
    ids=["query-null", "query-boolean", "query-untyped", "header", "path", "query-integer", "query-enum", "body"],
)
def test_not_negatives_avoid_text_read_as_valid(ctx_factory, location, schema, expected):
    # `null` or `true` are sent as the text "null" or "true", a valid string.
    ctx = ctx_factory(location=location, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, schema, CoverageScenario.MATCHES_NOT_SCHEMA) == expected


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


def test_negative_maxlength_emitted_with_constraining_format(negative_ctx):
    # uuid is fixed at 36 chars; the 11-char maxLength violation must still be emitted.
    schema = {"type": "string", "format": "uuid", "maxLength": 10}
    above_max = scenario_values(negative_ctx, schema, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    assert above_max, "Expected an above-maxLength negative case"
    assert all(isinstance(s, str) and len(s) == 11 for s in above_max)


def test_negative_maxlength_emitted_with_constraining_format_large_limit(negative_ctx):
    # unknown format can't produce a 2001-char string; the violation must still be emitted.
    schema = {"type": "string", "format": "duration", "maxLength": 2000, "minLength": 1}
    above_max = scenario_values(negative_ctx, schema, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    assert above_max, "Expected an above-maxLength negative case"
    assert all(isinstance(s, str) and len(s) == 2001 for s in above_max)


@pytest.mark.parametrize("max_length", [65536, 350000])
def test_negative_maxlength_above_buffer(negative_ctx, max_length):
    schema = {"type": "string", "maxLength": max_length}
    above_max = scenario_values(negative_ctx, schema, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    assert len(above_max) == 1
    assert len(above_max[0]) == max_length + 1


@pytest.mark.parametrize("multiple_of", [None, 2])
@pytest.mark.parametrize(
    ("schema", "values", "with_multiple_of"),
    [
        ({"type": "integer"}, [0, 2**63], [0, 2**63]),
        ({"type": "integer", "example": 2}, [2, 2**63], [2, 2**63]),
        ({"type": "integer", "example": 2, "default": 2}, [2, 2**63], [2, 2**63]),
        ({"type": "integer", "example": 2, "default": 4}, [2, 4, 2**63], [2, 4, 2**63]),
        ({"type": "integer", "default": 2}, [2, 2**63], [2, 2**63]),
        # `default: 0` / `example: 0` are valid spec hints; falsy must not skip them.
        ({"type": "integer", "default": 0}, [0, 2**63], [0, 2**63]),
        ({"type": "integer", "example": 0}, [0, 2**63], [0, 2**63]),
        # Falsy `default` alongside truthy `examples`: both must be emitted.
        ({"type": "integer", "default": 0, "examples": [1]}, [1, 0, 2**63], [0, 2**63]),
        ({"type": "integer", "examples": [42, 44]}, [42, 44, 2**63], [42, 44, 2**63]),
        # A `default` equal to `example` stays deduplicated when `examples` are also declared.
        ({"type": "number", "example": 1, "examples": [2], "default": 1.0}, [1, 2, 2**63], [2, 2**63]),
        ({"type": "number"}, [0, 2**63], [0, 2**63]),
        ({"type": "integer", "minimum": 5}, [5, 6, 2**63], [6, 8, 2**63]),
        ({"type": "number", "minimum": 5.5}, [5.5, 6.5, 2**63], [6, 8, 2**63]),
        ({"type": "integer", "maximum": 10}, [10, 9], [10, 8]),
        ({"type": "number", "maximum": 11.5}, [11.5, 10.5], [10, 8]),
        ({"type": "integer", "minimum": 5, "maximum": 10}, [5, 6, 10, 9], [6, 8, 10]),
        ({"type": "integer", "minimum": 5, "maximum": 6}, [5, 6], [6]),
        ({"type": "integer", "minimum": 5, "maximum": 5}, [5], None),
        (
            {"type": "integer", "minimum": 0, "exclusiveMinimum": False, "maximum": 30, "exclusiveMaximum": False},
            [0, 1, 30, 29],
            [0, 2, 30, 28],
        ),
        (
            {"type": "integer", "minimum": 0, "exclusiveMinimum": True, "maximum": 30, "exclusiveMaximum": True},
            [1, 2, 29, 28],
            [2, 4, 28, 26],
        ),
        (
            {"type": "number", "minimum": 0, "exclusiveMinimum": True, "maximum": 1, "exclusiveMaximum": True},
            [nextafter(0.0, inf), nextafter(1.0, -inf)],
            [],
        ),
        ({"type": "integer", "exclusiveMinimum": 5}, [6, 7, 2**63], [6, 8, 2**63]),
        ({"type": "integer", "exclusiveMaximum": 10}, [9, 8], [8, 6]),
        ({"type": "integer", "exclusiveMinimum": 5, "exclusiveMaximum": 10}, [6, 7, 9, 8], [6, 8]),
        (
            {"type": "integer", "minimum": 5, "exclusiveMinimum": 0, "maximum": 10, "exclusiveMaximum": 20},
            [5, 6, 10, 9],
            [6, 8, 10],
        ),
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
        ({"type": "object", "default": {"A": 42}}, [{"A": 42}]),
        ({"type": "object", "examples": [{"A": 42}, {"B": 43}]}, [{"A": 42}, {"B": 43}]),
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
                "properties": {"foo": {}},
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
        (
            {
                # No `type`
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
                "properties": {"foo": {"type": "integer", "default": 42}},
                "required": ["foo"],
            },
            [
                {"foo": 42},
                {"foo": 2**63},
            ],
        ),
        (
            {
                "type": "object",
                "properties": {"foo": {"type": "integer", "examples": [42, 43]}},
                "required": ["foo"],
            },
            [
                {"foo": 42},
                {"foo": 43},
                {"foo": 2**63},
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
        (
            {
                "type": "object",
                "required": ["foo"],
                "properties": {
                    "foo": {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                },
            },
            [
                {"foo": []},
                {
                    "foo": [
                        "",
                    ],
                },
            ],
        ),
        (
            {
                "type": "object",
                "properties": {"foo": {"type": "integer"}, "bar": {"type": "string"}},
                "required": ["foo"],
            },
            [
                {"bar": "", "foo": 0},
                {"foo": 0},
                {"foo": 2**63, "bar": ""},
            ],
        ),
        (
            {
                "type": "object",
                "properties": {
                    "foo-1": {
                        "type": "object",
                        "properties": {"foo-2": {"type": "integer"}},
                    }
                },
                "required": ["foo-1"],
            },
            [
                {"foo-1": {"foo-2": 0}},
                {"foo-1": {}},
                {"foo-1": {"foo-2": 2**63}},
            ],
        ),
        (
            {
                "type": "object",
                "properties": {
                    "foo-1": {
                        "type": "object",
                        "properties": {
                            "foo-2": {
                                "type": "object",
                                "properties": {
                                    "foo-3": {"type": "integer"},
                                },
                            },
                        },
                    }
                },
                "required": ["foo-1"],
            },
            [
                {"foo-1": {"foo-2": {"foo-3": 0}}},
                {"foo-1": {}},
                {"foo-1": {"foo-2": {}}},
                {"foo-1": {"foo-2": {"foo-3": 2**63}}},
            ],
        ),
        (
            {
                "type": "object",
                "properties": {
                    "foo-1": {"type": "integer", "minimum": 2},
                    "foo-2": {"type": "string", "minLength": 2},
                },
                "required": ["foo-1"],
            },
            [
                {"foo-1": 2, "foo-2": "00"},
                {"foo-1": 2},
                {"foo-1": 3, "foo-2": "00"},
                {"foo-1": 2**63, "foo-2": "00"},
                {"foo-1": 2, "foo-2": "000"},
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
        # Nested object with optional properties
        (
            {
                "type": "object",
                "properties": {
                    "req1": {"type": "string"},
                    "opt1": {
                        "type": "object",
                        "properties": {
                            "nested_req": {"type": "integer"},
                            "nested_opt": {"type": "boolean"},
                        },
                        "required": ["nested_req"],
                    },
                },
                "required": ["req1"],
            },
            [
                {"req1": "", "opt1": {"nested_req": 0, "nested_opt": False}},
                {"req1": ""},
                {"req1": "", "opt1": {"nested_req": 0}},
                {"req1": "", "opt1": {"nested_req": 2**63, "nested_opt": False}},
                {"req1": "", "opt1": {"nested_req": 0, "nested_opt": True}},
            ],
        ),
        # Object with all optional properties
        (
            {
                "type": "object",
                "properties": {
                    "opt1": {"type": "string"},
                    "opt2": {"type": "integer"},
                    "opt3": {"type": "boolean"},
                },
            },
            [
                {"opt1": "", "opt2": 0, "opt3": False},
                {"opt1": ""},
                {"opt2": 0},
                {"opt3": False},
                {"opt1": "", "opt2": 0},
                {},
                {"opt1": "", "opt2": 2**63, "opt3": False},
                {"opt1": "", "opt2": 0, "opt3": True},
            ],
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "maxItems": 5},
            [
                [0],
                [],
                [0, 0, 0, 0, 0],
                [0, 0, 0, 0],
                [2**63],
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
            {"type": "array", "items": {"enum": ["FOO"]}},
            [["FOO"], []],
        ),
        (
            {"type": "array", "items": {"enum": ["FOO"]}, "minItems": 1},
            [
                ["FOO"],
                ["FOO", "FOO"],
            ],
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "example": [1, 2, 3]},
            [
                [1, 2, 3],
                [0],
                [2**63],
            ],
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "example": [1, 2, 3], "default": [1, 2, 3]},
            [
                [1, 2, 3],
                [0],
                [2**63],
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
            {"type": "array", "items": {"type": "integer"}, "default": [1, 2, 3]},
            [
                [1, 2, 3],
                [0],
                [2**63],
            ],
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "examples": [[1, 2, 3], [4, 5, 6]]},
            [
                [1, 2, 3],
                [4, 5, 6],
                [0],
                [2**63],
            ],
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "minItems": 2},
            [
                [0, 0],
                [0, 0, 0],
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
        (
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"foo": {"type": "integer", "minimum": 5}},
                    "required": ["foo"],
                },
                "minItems": 1,
                "maxItems": 2,
            },
            [
                [{"foo": 5}],
                [{"foo": 5}, {"foo": 5}],
                [{"foo": 6}],
                [{"foo": 2**63}],
            ],
        ),
        (
            {"type": "array", "items": [{"type": "integer"}, {"type": "string"}], "minItems": 2, "maxItems": 5},
            [
                [0, ""],
                [0, "", None],
                [0, "", None, None, None],
                [0, "", None, None],
            ],
        ),
        # Single anyOf subschema
        ({"anyOf": [{"type": "integer"}]}, [0, 2**63]),
        ({"anyOf": [{"type": "boolean"}]}, [True, False]),
        # Multiple anyOf subschemas
        ({"anyOf": [{"type": "integer", "minimum": 2}, {"type": "boolean"}]}, [2, 3, 2**63, True, False]),
        ({"anyOf": [{"type": "integer"}, {"type": "string"}]}, [0, 2**63, ""]),
        ({"anyOf": [{"type": "boolean"}, {"type": "string"}]}, [True, False, ""]),
        # Nested anyOf
        (
            {
                "anyOf": [
                    {"type": "integer", "minimum": 2},
                    {
                        "anyOf": [
                            {"type": "boolean"},
                            {"type": "string"},
                        ]
                    },
                ]
            },
            [2, 3, 2**63, True, False, ""],
        ),
        (
            {
                "anyOf": [
                    {"type": "integer", "minimum": 2},
                    {
                        "anyOf": [
                            {"type": "boolean"},
                            {"type": "string"},
                            {"type": "null"},
                        ]
                    },
                ]
            },
            [2, 3, 2**63, True, False, "", None],
        ),
        # anyOf with other keywords
        (
            {
                "anyOf": [
                    {"type": "integer", "minimum": 5},
                    {"type": "integer", "maximum": 10},
                ]
            },
            [5, 6, 2**63, 10, 9],
        ),
        # Single allOf subschema
        ({"allOf": [{"type": "integer"}]}, [0, 2**63]),
        ({"allOf": [{"type": "boolean"}]}, [True, False]),
        # Multiple allOf subschemas
        (
            {
                "allOf": [
                    {"type": "integer"},
                    {"minimum": 5},
                ]
            },
            [5, 6, 2**63],
        ),
        (
            {
                "allOf": [
                    {"type": "string"},
                    {"minLength": 3},
                ]
            },
            ["000", "0000"],
        ),
        (
            {
                "allOf": [
                    {"type": "integer"},
                    {"minimum": 5},
                    {"maximum": 10},
                ]
            },
            [5, 6, 10, 9],
        ),
        # Nested allOf
        (
            {
                "allOf": [
                    {"type": "integer"},
                    {
                        "allOf": [
                            {"minimum": 5},
                            {"maximum": 10},
                        ]
                    },
                ]
            },
            [5, 6, 10, 9],
        ),
        (
            {
                "allOf": [
                    {"type": "string"},
                    {
                        "allOf": [
                            {"minLength": 3},
                            {"maxLength": 5},
                        ]
                    },
                ]
            },
            ["000", "0000", "00000"],
        ),
        # allOf with other keywords
        (
            {
                "allOf": [
                    {"type": "integer"},
                    {"minimum": 5},
                    {"maximum": 10},
                ],
                "exclusiveMinimum": 5,
            },
            [6, 7, 10, 9],
        ),
        # Unsatisfiable allOf - PCRE pattern not supported by Python regex
        (
            {
                "allOf": [
                    {"type": "string", "pattern": "^\\p{Tibetan}$"},
                    {"maxLength": 160},
                ]
            },
            [],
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
                "properties": {
                    "foo": {"type": "string", "maxLength": 3},
                    "bar": {"type": "string", "maxLength": 3},
                },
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
            ],
        ),
        (
            {
                "properties": {
                    "foo": {"type": "string", "maxLength": 3},
                },
                "additionalProperties": False,
            },
            [
                {
                    "foo": "true",
                },
                {
                    "foo": "null",
                },
                {
                    "foo": ["null", "null"],
                },
                {
                    "foo": "0000",
                },
                {
                    "foo": "",
                    "x-schemathesis-unknown-property": 42,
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
            {"type": "object", "maxProperties": 0},
            [0, 0.5, "true", "null", "AAA", ["null", "null"], {"x-schemathesis-additional": 42}],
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
        # Pattern inside properties
        ({"properties": {"username": SCHEMA_WITH_PATTERN}}, [{"username": "A"}, {"username": NOT_AA}]),
        # Pattern inside items
        ({"items": SCHEMA_WITH_PATTERN}, [["A"], [NOT_AA]]),
        # Pattern inside nested properties
        (
            {
                "properties": {"user": {"properties": {"id": SCHEMA_WITH_PATTERN}}},
            },
            [{"user": {"id": "A"}}, {"user": {"id": NOT_AA}}],
        ),
        # Pattern inside items of an array property
        (
            {
                "properties": {"tags": {"items": SCHEMA_WITH_PATTERN}},
            },
            [{"tags": ["A"]}, {"tags": [NOT_AA]}],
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
        # Pattern in combination with other keywords
        ({"pattern": "^A{2}$", "minLength": 3, "maxLength": 20}, ["AAA", "AA", "a" * 21]),
        # Pattern inside allOf
        ({"allOf": [SCHEMA_WITH_PATTERN, {"minLength": 5}]}, ["AA", "AAAAA"]),
    ],
)
def test_negative_pattern(negative_ctx, schema, expected):
    covered = cover_schema(negative_ctx, schema)
    assert covered == expected
    assert_unique(covered)


# Nothing satisfies `{"not": {}}`, so the values covering it are described by what they are not, not by their type.
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"not": {}}, "Value is not allowed"),
        (
            {"type": "object", "properties": {"a": {"not": {}}}},
            "a: Value is not allowed",
        ),
    ],
    ids=["root", "property"],
)
def test_negative_forbidden_schema_description(negative_ctx, schema, expected):
    descriptions = {value.description for value in cover_schema_iter(negative_ctx, schema)}
    assert expected in descriptions, descriptions


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "null"}, ["Valid null value"]),
        (
            {"type": "object", "additionalProperties": {"type": "null"}},
            ["Valid object", "Object with additional property: Valid null value"],
        ),
    ],
    ids=["root", "additional-property"],
)
def test_positive_null_description(positive_ctx, schema, expected):
    assert [value.description for value in cover_schema_iter(positive_ctx, schema)] == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"not": {"type": "string"}},
            {(CoverageScenario.MATCHES_NOT_SCHEMA, "Value matches the 'not' schema", "/not")},
        ),
        (
            {"properties": {"name": {"not": {"type": "string"}}}},
            {(CoverageScenario.MATCHES_NOT_SCHEMA, "name: Value matches the 'not' schema", "/properties/name/not")},
        ),
    ],
    ids=["root", "property"],
)
def test_negative_not_metadata(ctx_factory, schema, expected):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    assert {(value.scenario, value.description, value.location) for value in cover_schema_iter(ctx, schema)} == expected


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
        (
            {"type": "object", "propertyNames": {"minLength": 3}},
            [0, 0.5, "true", "null", "AAA", ["null", "null"], {"AA": ""}],
        ),
    ],
)
def test_negative_property_names(ctx_factory, schema, expected):
    # `propertyNames` arrived in Draft 6; only dialects whose validator enforces it get the negation.
    negative_ctx = ctx_factory(
        generation_modes=[GenerationMode.NEGATIVE], validator_cls=jsonschema_rs.Draft202012Validator
    )
    assert_covers_negative(negative_ctx, schema, expected)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"type": "null"}}, "propertyNames": {"pattern": "^[0-9]{3}$"}},
        {"type": "object", "properties": {"abc": {"type": "null"}}, "propertyNames": {"maxLength": 2}},
        {
            "type": "object",
            "properties": {"a": {"type": "null"}, "bbb": {"type": "boolean"}},
            "propertyNames": {"minLength": 3},
        },
    ],
    ids=["pattern", "max-length", "one-name-allowed"],
)
def test_positive_object_respects_property_names(ctx_factory, schema):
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


# Draft 4 validators ignore `propertyNames`, so the properties beside it stay coverable.
def test_positive_object_covers_properties_beside_ignored_property_names(ctx_factory):
    schema = {"type": "object", "properties": {"a": {"type": "null"}}, "propertyNames": {"pattern": "^[0-9]{3}$"}}
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft4Validator,
    )
    assert {"a": None} in cover_schema(ctx, schema)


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


def test_negative_pattern_reuse_stamps_current_location(negative_ctx):
    # Two properties share a regex, so the second reuses the first's search result - with its own pointer.
    inner = {"type": "string", "pattern": "^[QZ]{4}-memo-probe$"}
    assert [
        (value.value, value.location)
        for value in cover_schema_iter(
            negative_ctx, {"type": "object", "properties": {"alpha": inner, "beta": dict(inner)}}
        )
        if value.scenario is CoverageScenario.INVALID_PATTERN
    ] == [
        ({"alpha": "", "beta": "QQQQ-memo-probe"}, "/properties/alpha/pattern"),
        ({"alpha": "QQQQ-memo-probe", "beta": ""}, "/properties/beta/pattern"),
    ]


def test_negative_type_reuse_stamps_current_location(negative_ctx):
    # The same property schema recurs at two pointers; the reused type violation must have its own.
    inner = {"type": "string", "minLength": 3}
    assert [
        (value.value, value.location)
        for value in cover_schema_iter(
            negative_ctx, {"type": "object", "properties": {"alpha": inner, "beta": dict(inner)}}
        )
        if value.scenario is CoverageScenario.INCORRECT_TYPE and isinstance(value.value, dict)
    ] == [
        ({"alpha": 0, "beta": "000"}, "/properties/alpha/type"),
        ({"alpha": "000", "beta": 0}, "/properties/beta/type"),
    ]


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (".*", []),
        ("[\\s\\S]", []),
        ("a\\Z", ["0"]),
        ("^[a-z]+$", ["0"]),
    ],
    ids=["matched-by-everything", "matched-by-every-non-empty-string", "unreadable-by-the-validator", "violable"],
)
def test_pattern_violations_only_where_a_value_can_break_the_pattern(negative_ctx, pattern, expected):
    assert (
        scenario_values(
            negative_ctx, {"type": "string", "minLength": 1, "pattern": pattern}, CoverageScenario.INVALID_PATTERN
        )
        == expected
    )


# Ten optional characters plus a dash, then a fixed 36-character tail: 36 or 47 characters, never anything between.
SPLIT_UUID_PATTERN = r"^([0-9a-f]{10}-|)[A-Fa-f0-9]{8}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{12}$"


@pytest.mark.parametrize(
    ("pattern", "length"),
    [
        (r"aws\.partner(/[\.\-_A-Za-z0-9]+){2,}", 256),
        (r"^[a-zA-Z0-9](-*[a-zA-Z0-9])*$", 256),
        (r"^(https?):\/\/([^\s]*)", 2048),
        (r"^(?!\s).+@([a-zA-Z0-9_\-\.]+)\.([a-zA-Z]{2,5})$", 256),
        (SPLIT_UUID_PATTERN, 47),
        # A repeat spanning two lengths blows up into catastrophic backtracking unless the rewrite pins one.
        (r"^([A-Za-z](-|_|.)?)+$", 101),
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


@pytest.mark.parametrize(
    ("pattern", "length"),
    [
        (r"^(a+)\1$", 8),
        (r"^(a)(?:\1)*$", 40),
        (r"^(?:ab|abcd)+$", 8),
        (r"^(?:ab|abcd){2}$", 8),
        (r"^(?:ab)++$", 40),
        (r"^(?:^)*[a-z]+$", 8),
        (r"^(?:abc){1,2}$", 6),
        (r"^(?=[a-z]{3})[a-z]+$", 8),
        (r"^(?=(a))\1[a-z]*$", 8),
    ],
)
def test_positive_string_conforms_for_a_pattern_the_length_walk_cannot_pin(positive_ctx, pattern, length):
    # These patterns resist the length rewrite, so lengths are drawn, each above what the pattern emits on its own.
    schema = {"type": "string", "pattern": pattern, "minLength": length, "maxLength": length}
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
        ("a", 2, None),
        ("^a", 2, None),
        ("a$", 2, None),
        ("a", 3, 5),
        ("a|^bc$", 4, None),
        ("^(?! )", 1, None),
        ("^(?=a)", 1, None),
        (r"^(?=.*\S)", 1, None),
    ],
)
def test_positive_string_extends_past_an_unanchored_pattern_match(positive_ctx, pattern, min_length, max_length):
    # `pattern` is a search, so a match shorter than `minLength` still fits inside a longer string.
    schema = {"type": "string", "pattern": pattern, "minLength": min_length}
    if max_length is not None:
        schema["maxLength"] = max_length
    assert_covered_values_conform(positive_ctx, schema)


def test_positive_string_skips_a_window_no_length_can_satisfy(positive_ctx):
    # `minLength` above `maxLength` leaves nothing to aim at, and searching for it never ends.
    assert cover_schema(positive_ctx, {"type": "string", "pattern": r"^[a-z]+$", "minLength": 40, "maxLength": 8}) == []


def test_positive_string_skips_a_length_the_pattern_cannot_produce(positive_ctx):
    assert (
        cover_schema(positive_ctx, {"type": "string", "pattern": SPLIT_UUID_PATTERN, "minLength": 46, "maxLength": 46})
        == []
    )


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": "string", "maxLength": 2147483647},
        {"type": "string", "minLength": 1, "description": "text", "xml": {"name": "X"}},
    ],
    ids=["bare-string", "huge-max-length", "annotations-only"],
)
def test_no_type_violation_when_the_schema_accepts_every_stringified_value(negative_ctx, schema):
    # A query value reaches the server as text, so a schema accepting every string has no type violation.
    assert scenario_values(negative_ctx, schema, CoverageScenario.INCORRECT_TYPE) == []


def _wire_values(location, value):
    # A query list reaches the server as one repeated parameter per item.
    if location == ParameterLocation.QUERY and isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "minLength": 2},
        {"type": "string", "maxLength": 3},
        {"type": "string", "enum": ["a"]},
        {"type": "integer"},
    ],
    ids=["min-length", "max-length", "enum", "non-string"],
)
def test_type_violations_break_the_schema_once_stringified(negative_ctx, schema):
    values = scenario_values(negative_ctx, schema, CoverageScenario.INCORRECT_TYPE)
    validator = jsonschema_rs.Draft4Validator(schema)
    assert values and not any(
        validator.is_valid(item) for value in values for item in _wire_values(ParameterLocation.QUERY, value)
    )


@pytest.mark.parametrize(
    ("location", "schema", "expected"),
    [
        (ParameterLocation.QUERY, {"type": "string", "pattern": "[0-9]"}, ["true", "null", ["null", "null"]]),
        (ParameterLocation.QUERY, {"type": "string", "minLength": 5}, [0, 0.5, "true", "null", ["null", "null"]]),
        (ParameterLocation.QUERY, {"type": "string", "enum": ["alpha"]}, [0, 0.5, "true", "null", ["null", "null"]]),
        (
            ParameterLocation.QUERY,
            {"type": "integer", "minimum": 5},
            [0.5, "true", "null", "AAA", ["null", "null"], ""],
        ),
        (ParameterLocation.QUERY, {"type": "boolean"}, [2, 0.5, "null", "AAA", ["null", "null"]]),
        (ParameterLocation.PATH, {"type": "string", "pattern": "[0-9]"}, ["true", "null", "null,null"]),
        (ParameterLocation.HEADER, {"type": "string", "pattern": "[0-9]"}, [True, None, [None, None], {}]),
        (ParameterLocation.HEADER, {"type": "string", "maxLength": 3}, [True, None, [None, None]]),
        (ParameterLocation.HEADER, {"type": "boolean"}, [2, 0.5, None, "AAA", [None, None], {}]),
    ],
    ids=[
        "query-pattern",
        "query-min-length",
        "query-enum",
        "query-integer-bound",
        "query-boolean",
        "path-pattern",
        "header-pattern",
        "header-max-length",
        "header-boolean",
    ],
)
def test_type_violations_cover_every_wrong_type_the_schema_turns_down(ctx_factory, location, schema, expected):
    ctx = ctx_factory(location=location, generation_modes=[GenerationMode.NEGATIVE])
    values = scenario_values(ctx, schema, CoverageScenario.INCORRECT_TYPE)
    assert values == expected
    validator = jsonschema_rs.Draft4Validator(schema)
    assert not any(validator.is_valid(item) for value in values for item in _wire_values(location, value))


def test_negative_pattern_with_incompatible_length(negative_ctx):
    schema = {
        "minLength": 6,
        "maxLength": 20,
        "pattern": "^[a-zA-Z]{4}-\\d{4,15}$",
    }
    assert_covers_negative(negative_ctx, schema, ["AAAA-", "a" * 21, "AAAAAA"])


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
                "allOf": [
                    {"type": "integer"},
                    {"minimum": 5},
                ],
            },
            [4, 0.5, "true", "null", "AAA", ["null", "null"]],
        ),
        (
            {
                "anyOf": [
                    {"minimum": 5},
                    {"type": "string"},
                ],
            },
            [],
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
        (
            {
                "allOf": [
                    {"type": "string", "pattern": 0.0},
                    {"maxLength": 160},
                ]
            },
            ["a" * 161],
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
        ({"type": "number", "minimum": 0, "maximum": 100}, {"/minimum", "/maximum", "/type"}),
        (
            {"type": "array", "items": {"type": "string", "pattern": "^[a-z]+$"}},
            {"/items/pattern", "/items/type", "/type"},
        ),
        (
            {"type": "array", "items": [{"type": "integer"}, {"type": "string", "minLength": 2}]},
            {"/items/0/type", "/items/1/type", "/items/1/minLength", "/type"},
        ),
        (
            {"type": "object", "properties": {"name": {"type": "string", "minLength": 3}}},
            {"/properties/name/minLength", "/type", "/properties/name/type"},
        ),
        ({"type": "string", "enum": ["red", "green", "blue"]}, {"/enum", "/type"}),
        (
            {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}},
            {"/required", "/type", "/properties/id/type"},
        ),
        ({"type": "string", "format": "email"}, {"/format", "/type"}),
        ({"anyOf": [{"type": "integer"}, {"type": "boolean"}]}, {"/anyOf/0/type"}),
        (
            {"type": "object", "additionalProperties": False},
            {"/additionalProperties", "/type"},
        ),
        (
            {"type": "object", "patternProperties": {"^meta": {"type": "string"}}},
            {"/type"},
        ),
        (
            {
                "type": "object",
                "properties": {
                    "user": {
                        "type": "object",
                        "properties": {
                            "address": {"type": "object", "properties": {"street": {"type": "string", "minLength": 5}}}
                        },
                    }
                },
            },
            {
                "/properties/user/properties/address/properties/street/minLength",
                "/properties/user/properties/address/properties/street/type",
                "/properties/user/properties/address/type",
                "/properties/user/type",
                "/type",
            },
        ),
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
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"type": "array", "minItems": 1, "maxItems": 2},
            {
                (CoverageScenario.ARRAY_ABOVE_MAX_ITEMS, "Array with more items than allowed by maxItems", "/maxItems"),
                (
                    CoverageScenario.ARRAY_BELOW_MIN_ITEMS,
                    "Array with fewer items than allowed by minItems",
                    "/minItems",
                ),
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
            },
        ),
        (
            {"type": "array", "minItems": 3, "maxItems": 200, "uniqueItems": True, "items": {"type": "integer"}},
            {
                (CoverageScenario.ARRAY_ABOVE_MAX_ITEMS, "Array with more items than allowed by maxItems", "/maxItems"),
                (
                    CoverageScenario.ARRAY_BELOW_MIN_ITEMS,
                    "Array with fewer items than allowed by minItems",
                    "/minItems",
                ),
                (CoverageScenario.INCORRECT_TYPE, "Array with invalid items: Incorrect type", "/items/type"),
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.NON_UNIQUE_ITEMS, "Non-unique items", "/uniqueItems"),
            },
        ),
        (
            {"type": "string", "minLength": 1, "maxLength": 4},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.STRING_ABOVE_MAX_LENGTH, "String larger than maxLength", "/maxLength"),
                (CoverageScenario.STRING_BELOW_MIN_LENGTH, "String smaller than minLength", "/minLength"),
            },
        ),
        (
            {"type": "string", "minLength": 3, "pattern": "^a+$"},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INVALID_PATTERN, "Value not matching the '^a+$' pattern", "/pattern"),
                (CoverageScenario.STRING_BELOW_MIN_LENGTH, "String smaller than minLength", "/minLength"),
            },
        ),
        (
            {"type": "number", "minimum": 1, "maximum": 10, "multipleOf": 0.5},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.NOT_MULTIPLE_OF, "Non-multiple of 0.5", "/multipleOf"),
                (CoverageScenario.VALUE_ABOVE_MAXIMUM, "Value greater than maximum", "/maximum"),
                (CoverageScenario.VALUE_BELOW_MINIMUM, "Value smaller than minimum", "/minimum"),
            },
        ),
        (
            {"type": "number", "exclusiveMinimum": 1, "exclusiveMaximum": 10},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.VALUE_ABOVE_MAXIMUM, "Value greater than maximum", "/exclusiveMaximum"),
                (CoverageScenario.VALUE_BELOW_MINIMUM, "Value smaller than minimum", "/exclusiveMinimum"),
            },
        ),
        (
            {"type": "string", "enum": ["a", 1]},
            {
                (CoverageScenario.INCORRECT_TYPE, "Enum value with type mismatching the declared 'type'", "/enum"),
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INVALID_ENUM_VALUE, "Invalid enum value", "/enum"),
            },
        ),
        (
            {"type": "object", "patternProperties": {"^x": {"type": "integer"}}, "propertyNames": {"maxLength": 3}},
            {
                (
                    CoverageScenario.INCORRECT_TYPE,
                    "Object with invalid pattern key 'x' ('^x') value: Incorrect type",
                    "/patternProperties/^x/type",
                ),
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (
                    CoverageScenario.OBJECT_INVALID_PROPERTY_NAME,
                    "Object with property name violating propertyNames: String larger than maxLength",
                    "/propertyNames/maxLength",
                ),
            },
        ),
        (
            {"type": "string", "format": "date"},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INVALID_FORMAT, "Value not matching the 'date' format", "/format"),
            },
        ),
        (
            {"type": "string", "pattern": "^a+$"},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INVALID_PATTERN, "Value not matching the '^a+$' pattern", "/pattern"),
            },
        ),
        (
            {"type": "integer", "items": {"type": "string"}},
            {
                (
                    CoverageScenario.INCORRECT_TYPE,
                    "Array value for a schema whose declared type forbids arrays",
                    "/items",
                ),
                (CoverageScenario.INCORRECT_TYPE, "Array with invalid items: Incorrect type", "/items/type"),
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
            },
        ),
        (
            {"type": "string", "properties": {"a": {"type": "string"}}},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INCORRECT_TYPE, "Object body where non-object type expected", "/properties"),
                (CoverageScenario.INCORRECT_TYPE, "a: Incorrect type", "/properties/a/type"),
            },
        ),
        (
            {"type": "object", "minProperties": 2, "properties": {"a": {"type": "string"}}},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INCORRECT_TYPE, "a: Incorrect type", "/properties/a/type"),
                (
                    CoverageScenario.OBJECT_BELOW_MIN_PROPERTIES,
                    "Object with fewer properties than allowed by minProperties",
                    "/minProperties",
                ),
            },
        ),
        (
            {"type": "object", "maxProperties": 1},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (
                    CoverageScenario.OBJECT_ABOVE_MAX_PROPERTIES,
                    "Object with more properties than allowed by maxProperties",
                    "/maxProperties",
                ),
            },
        ),
        (
            {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INCORRECT_TYPE, "a: Incorrect type", "/properties/a/type"),
                (
                    CoverageScenario.OBJECT_UNEXPECTED_PROPERTIES,
                    "Object with unexpected properties",
                    "/additionalProperties",
                ),
            },
        ),
        (
            {"type": "array", "items": {"type": "string", "minLength": 2}},
            {
                (CoverageScenario.INCORRECT_TYPE, "Array with invalid items: Incorrect type", "/items/type"),
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (
                    CoverageScenario.STRING_BELOW_MIN_LENGTH,
                    "Array with invalid items: String smaller than minLength",
                    "/items/minLength",
                ),
            },
        ),
        (
            {"type": "integer", "uniqueItems": True},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.NON_UNIQUE_ITEMS, "Non-unique items", "/uniqueItems"),
                (CoverageScenario.UNIQUE_ITEMS_ARRAY, "Unique items array", "/uniqueItems"),
            },
        ),
        (
            {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}},
            {
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
                (CoverageScenario.INCORRECT_TYPE, "a: Incorrect type", "/properties/a/type"),
                (CoverageScenario.INCORRECT_TYPE, "b: Incorrect type", "/properties/b/type"),
            },
        ),
        (
            {"type": "array", "prefixItems": [{"type": "string"}]},
            {
                (
                    CoverageScenario.INCORRECT_TYPE,
                    "Array with invalid item at index 0: Incorrect type",
                    "/prefixItems/0/type",
                ),
                (CoverageScenario.INCORRECT_TYPE, "Incorrect type", "/type"),
            },
        ),
    ],
    ids=[
        "array-bounds",
        "unique-integer-array",
        "string-length",
        "string-pattern-and-min-length",
        "number-bounds-and-multiple-of",
        "number-exclusive-bounds",
        "enum-type-mismatch",
        "pattern-properties-and-names",
        "format",
        "pattern",
        "items-on-non-array",
        "properties-on-non-object",
        "min-properties",
        "max-properties",
        "no-additional-properties",
        "invalid-items",
        "unique-items-on-non-array",
        "two-properties",
        "prefix-items",
    ],
)
def test_negative_value_scenario_description_and_location(ctx_factory, schema, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert {(value.scenario, value.description, value.location) for value in cover_schema_iter(ctx, schema)} == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "boolean"}},
            {
                (CoverageScenario.MAXIMUM_ITEMS_ARRAY, "Maximum items array"),
                (CoverageScenario.NEAR_BOUNDARY_ITEMS_ARRAY, "Near-boundary items array"),
                (CoverageScenario.VALID_ARRAY, "Single-item array: Valid boolean value"),
                (CoverageScenario.VALID_ARRAY, "Valid array"),
            },
        ),
        (
            {"type": "array", "items": {"enum": ["a", "b"]}},
            {
                (CoverageScenario.ENUM_VALUE_ITEMS_ARRAY, "Enum value from available for items array"),
                (CoverageScenario.VALID_ARRAY, "Valid array"),
            },
        ),
        (
            {"type": "array", "minItems": 2, "maxItems": 5, "items": {"type": "integer"}},
            {
                (CoverageScenario.MAXIMUM_ITEMS_ARRAY, "Maximum items array"),
                (CoverageScenario.NEAR_BOUNDARY_ITEMS_ARRAY, "Near-boundary items array"),
                (CoverageScenario.VALID_ARRAY, "Valid array"),
            },
        ),
        (
            {"type": "string", "minLength": 2, "maxLength": 5},
            {
                (CoverageScenario.MAXIMUM_LENGTH_STRING, "Maximum length string"),
                (CoverageScenario.MINIMUM_LENGTH_STRING, "Minimum length string"),
                (CoverageScenario.NEAR_BOUNDARY_LENGTH_STRING, "Near-boundary length string"),
            },
        ),
        (
            {"type": "number", "minimum": 1, "maximum": 10},
            {
                (CoverageScenario.MAXIMUM_VALUE, "Maximum value"),
                (CoverageScenario.MINIMUM_VALUE, "Minimum value"),
                (CoverageScenario.NEAR_BOUNDARY_NUMBER, "Near-boundary number"),
            },
        ),
        (
            {"type": "integer", "exclusiveMinimum": 1, "exclusiveMaximum": 10},
            {
                (CoverageScenario.MAXIMUM_VALUE, "Maximum value"),
                (CoverageScenario.MINIMUM_VALUE, "Minimum value"),
                (CoverageScenario.NEAR_BOUNDARY_NUMBER, "Near-boundary number"),
            },
        ),
        (
            {"type": "object", "required": ["a"], "properties": {"a": {"type": "boolean"}, "b": {"type": "null"}}},
            {
                (CoverageScenario.OBJECT_ONLY_REQUIRED, "Object with only required properties"),
                (CoverageScenario.VALID_OBJECT, "Object with valid 'a' value: Valid boolean value"),
                (CoverageScenario.VALID_OBJECT, "Valid object"),
            },
        ),
        (
            {"type": "object", "properties": {"a": {"type": "boolean"}}, "additionalProperties": {"type": "boolean"}},
            {
                (CoverageScenario.OBJECT_ADDITIONAL_PROPERTY, "Object with additional property: Valid boolean value"),
                (CoverageScenario.OBJECT_ONLY_REQUIRED, "Object with only required properties"),
                (CoverageScenario.VALID_OBJECT, "Object with valid 'a' value: Valid boolean value"),
                (CoverageScenario.VALID_OBJECT, "Valid object"),
            },
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "boolean"}},
                "example": {"a": True},
                "default": {"a": False},
            },
            {
                (CoverageScenario.DEFAULT_VALUE, "Default value"),
                (CoverageScenario.EXAMPLE_VALUE, "Example value"),
                (CoverageScenario.OBJECT_ONLY_REQUIRED, "Object with only required properties"),
                (CoverageScenario.VALID_OBJECT, "Object with valid 'a' value: Valid boolean value"),
            },
        ),
        (
            {"type": "string", "examples": ["x", "y"], "default": "z"},
            {
                (CoverageScenario.DEFAULT_VALUE, "Default value"),
                (CoverageScenario.EXAMPLE_VALUE, "Example value"),
                (CoverageScenario.OVERSIZED_STRING, "String longer than common implicit limits"),
            },
        ),
        (
            {"type": "string", "example": "e"},
            {
                (CoverageScenario.EXAMPLE_VALUE, "Example value"),
                (CoverageScenario.OVERSIZED_STRING, "String longer than common implicit limits"),
            },
        ),
        ({"const": 5}, {(CoverageScenario.CONST_VALUE, "Const value")}),
        ({"enum": [1, 2]}, {(CoverageScenario.ENUM_VALUE, "Enum value")}),
        ({"type": "boolean"}, {(CoverageScenario.VALID_BOOLEAN, "Valid boolean value")}),
        (
            {"type": "string"},
            {
                (CoverageScenario.OVERSIZED_STRING, "String longer than common implicit limits"),
                (CoverageScenario.VALID_STRING, "Valid string"),
            },
        ),
        (
            {"type": "number"},
            {
                (CoverageScenario.LARGE_NUMBER, "Number beyond common integer widths"),
                (CoverageScenario.VALID_NUMBER, "Valid number"),
            },
        ),
        (
            {"type": "string", "minLength": 2, "maxLength": 3},
            {
                (CoverageScenario.MINIMUM_LENGTH_STRING, "Minimum length string"),
                (CoverageScenario.NEAR_BOUNDARY_LENGTH_STRING, "Near-boundary length string"),
            },
        ),
    ],
    ids=[
        "array-bounds-with-single-item",
        "enum-items",
        "array-bounds",
        "string-length",
        "number-bounds",
        "integer-exclusive-bounds",
        "required-property",
        "additional-properties",
        "object-example-and-default",
        "string-examples-and-default",
        "string-example",
        "const",
        "enum",
        "boolean",
        "string",
        "number",
        "adjacent-length-bounds",
    ],
)
def test_positive_value_scenario_and_description(ctx_factory, schema, expected):
    ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.POSITIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    assert {(value.scenario, value.description) for value in cover_schema_iter(ctx, schema)} == expected


def test_positive_null_scenario(ctx_factory):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    assert [value.scenario for value in cover_schema_iter(ctx, {"type": "null"})] == [CoverageScenario.NULL_VALUE]


@pytest.mark.parametrize(
    "ctx, expected",
    (
        (
            "positive_ctx",
            [
                {"name": "0"},
                {"name": "00"},
                {"name": "0" * 4000},
                {"name": "0" * 3999},
            ],
        ),
        (
            "negative_ctx",
            [
                {"name": "0" * 4001},
                {
                    "name": "",
                },
                {},
                0,
                0.5,
                "true",
                "null",
                "AAA",
                [
                    "null",
                    "null",
                ],
            ],
        ),
    ),
)
def test_generate_large_string(request, ctx, expected):
    ctx = request.getfixturevalue(ctx)
    schema = {
        "properties": {
            "name": {"maxLength": 4000, "minLength": 1, "pattern": "^[\\w\\W]+$", "type": "string"},
        },
        "required": ["name"],
        "type": "object",
    }
    assert cover_schema(ctx, schema) == expected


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
                "$defs": {"UserId": {"type": "integer", "minimum": 1}},
                "type": "object",
                "properties": {"id": {"$ref": "#/$defs/UserId"}},
                "required": ["id"],
            },
            [{"id": 1}, {"id": 2}, {"id": 2**63}],
        ),
        (
            {
                "$defs": {"Tag": {"type": "string", "enum": ["red", "blue"]}},
                "type": "array",
                "items": {"$ref": "#/$defs/Tag"},
            },
            [["red"], [], ["blue"]],
        ),
        (
            {
                "$defs": {
                    "BaseString": {"type": "string"},
                    "LimitedString": {"allOf": [{"$ref": "#/$defs/BaseString"}, {"maxLength": 3}]},
                },
                "$ref": "#/$defs/LimitedString",
            },
            ["000", "00"],
        ),
        (
            {
                "$defs": {
                    "PositiveInt": {"type": "integer", "minimum": 1},
                    "NegativeInt": {"type": "integer", "maximum": -1},
                },
                "anyOf": [
                    {"$ref": "#/$defs/PositiveInt"},
                    {"$ref": "#/$defs/NegativeInt"},
                ],
            },
            [1, 2, 2**63, -1, -2],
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
    ids=["basic", "properties", "array", "nested", "combinators", "bool"],
)
def test_positive_bundled_schema_refs(positive_ctx, schema, expected):
    positive_ctx.root_schema = schema
    assert_covers(positive_ctx, schema, expected)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"$defs": {"PositiveInt": {"type": "integer", "minimum": 1}}, "$ref": "#/$defs/PositiveInt"},
            [0.5, "true", "null", "AAA", ["null", "null"], "", 0],
        ),
        (
            {
                "$defs": {"RequiredString": {"type": "string", "minLength": 3}},
                "type": "object",
                "properties": {"name": {"$ref": "#/$defs/RequiredString"}},
                "required": ["name"],
            },
            [
                0,
                0.5,
                "true",
                "null",
                "AAA",
                ["null", "null"],
                {"name": 0},
                {"name": "00"},
                {},
            ],
        ),
        (
            {
                "$defs": {"Email": {"type": "string", "format": "email", "maxLength": 10}},
                "type": "object",
                "properties": {"contact": {"$ref": "#/$defs/Email"}},
            },
            [
                0,
                0.5,
                "true",
                "null",
                "AAA",
                [
                    "null",
                    "null",
                ],
                {
                    "contact": 0,
                },
                {
                    "contact": 0.5,
                },
                {
                    "contact": "true",
                },
                {
                    "contact": "null",
                },
                {
                    "contact": [
                        "null",
                        "null",
                    ],
                },
                {"contact": ""},
                {"contact": AnyString()},
            ],
        ),
    ],
    ids=["basic", "properties", "nested"],
)
def test_negative_bundled_schema_refs(negative_ctx, schema, expected):
    negative_ctx.root_schema = schema
    assert_covers_negative(negative_ctx, schema, expected)


@pytest.mark.parametrize(
    ("schema", "min_expected_negative_count", "should_have_positive"),
    [
        # Negatives are values that match the inner schema
        ({"not": {"type": "string", "maxLength": 10}}, 1, True),
        ({"not": {"type": "null"}}, 1, True),
        # Everything matches `{}`, so every value is negative and no positive exists
        ({"not": {}}, 1, False),
        ({"not": {"type": "integer"}}, 1, True),
    ],
    ids=["maxLength", "null", "empty", "integer"],
)
def test_not_schema_generation_modes_consistency(
    ctx_factory, schema, min_expected_negative_count, should_have_positive
):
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

    if should_have_positive:
        assert len(all_positive) > 0, "All mode should generate positive cases for 'not' schemas"

    assert len(negative_only_positive) == 0, (
        f"Negative mode should not generate positive cases, but got {len(negative_only_positive)}"
    )


@pytest.mark.parametrize(
    ("schema", "ty"),
    [
        (
            {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            "object",
        ),
        (
            {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "array",
        ),
        (
            {"properties": {"name": {"type": "string"}}, "required": ["name"]},
            None,
        ),
    ],
    ids=["object", "array", "implicit-object"],
)
def test_cover_positive_for_type_yields_nothing_in_negative_mode(ctx_factory, schema, ty):
    ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE])
    assert list(_cover_positive_for_type(ctx, schema, ty)) == []


def test_generate_from_schema_returns_fresh_copy_of_cached_value(ctx_factory):
    ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE])
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "additionalProperties": {"type": "string"},
    }

    first = ctx.generate_from_schema(schema)
    pristine = deepclone(first)
    first["mutated"] = True
    second = ctx.generate_from_schema(deepclone(schema))
    second["mutated"] = True

    assert ctx.generate_from_schema(deepclone(schema)) == pristine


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


def test_generate_from_schema_caches_unsatisfiable_verdict(positive_ctx):
    # A JS-style `/.../` pattern never matches; the second call raises Unsatisfiable from the cached sentinel.
    schema = {"type": "string", "pattern": "/^x$/", "format": "date-time"}
    with pytest.raises(Unsatisfiable):
        positive_ctx.generate_from_schema(schema)
    with pytest.raises(Unsatisfiable):
        positive_ctx.generate_from_schema(schema)


def test_generate_from_schema_serves_cached_value(positive_ctx):
    # The second identical call comes from the cache.
    assert positive_ctx.generate_from_schema({"type": "string"}) == positive_ctx.generate_from_schema(
        {"type": "string"}
    )


@pytest.mark.parametrize(
    "schema",
    [
        # maxLength shorter than the pattern's minimum match (30 chars)
        {
            "type": "string",
            "pattern": "arn:aws:kinesisvideo:[a-z0-9-]+:[0-9]+:[a-z]+/[a-zA-Z0-9_.-]+/[0-9]+",
            "minLength": 1,
            "maxLength": 5,
        },
        # minLength exceeds a fixed-length pattern's max (34 chars)
        {"type": "string", "pattern": "^AC[0-9a-fA-F]{32}$", "minLength": 50, "maxLength": 100},
        # maxLength below a fixed-length pattern's min
        {"type": "string", "pattern": "^AC[0-9a-fA-F]{32}$", "maxLength": 10},
    ],
)
def test_generate_from_schema_pattern_length_incompatible(positive_ctx, schema):
    # Pattern bounds make the length constraint structurally impossible.
    with pytest.raises(Unsatisfiable):
        positive_ctx.generate_from_schema(schema)


@pytest.mark.parametrize("update_pattern", [None, update_quantifier])
@pytest.mark.parametrize(
    ("fmt", "pattern", "length"),
    [("email", r"^[^@]+@[^@]+\.[^@]+$", length) for length in [63, 64, 253, 254]]
    + [("uri", r"^https?://.+$", 100), ("date-time", r"^.+T.+$", 26)],
)
def test_bounded_format_pattern_keeps_exact_length(ctx_factory, update_pattern, fmt, pattern, length):
    ctx = ctx_factory(update_pattern=update_pattern)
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


def test_positive_string_skips_infeasible_boundary_lengths(positive_ctx):
    # The pattern's shortest match is ~30 chars, so the length-1 boundary must be skipped without a Hypothesis timeout.
    schema = {
        "type": "string",
        "pattern": "arn:aws:kinesisvideo:[a-z0-9-]+:[0-9]+:[a-z]+/[a-zA-Z0-9_.-]+/[0-9]+",
        "minLength": 1,
        "maxLength": 1024,
    }
    covered = list(_positive_string(positive_ctx, schema))
    assert [len(value.value) for value in covered] == [30, 1024, 1023]
    assert_conform(covered, schema)


@pytest.mark.parametrize(
    "schema",
    [
        # Boundary-length variants only generate quickly once the bound is baked into the quantifier.
        {"type": "string", "pattern": "[A-Za-z][A-Za-z0-9_.-]*", "minLength": 1, "maxLength": 255},
        {"type": "string", "pattern": "[a-z0-9_][a-z0-9_-]+[a-z0-9_]", "minLength": 3, "maxLength": 63},
        {"type": "string", "pattern": "[a-z][0-9]+", "minLength": 4, "maxLength": 12},
    ],
)
def test_unanchored_pattern_boundary_lengths_conform(positive_ctx, schema):
    covered = list(_positive_string(positive_ctx, schema))
    assert covered
    assert_conform(covered, schema)


@pytest.mark.parametrize("location", [ParameterLocation.HEADER, ParameterLocation.COOKIE])
def test_header_pattern_requiring_non_alnum_skips_positive_string(ctx_factory, location):
    # Header/cookie values are alphanumeric-only; an ARN's literal `:` can't satisfy that, so nothing is emitted.
    ctx = ctx_factory(location=location, generation_modes=[GenerationMode.POSITIVE])
    schema = {
        "type": "string",
        "pattern": "arn:[a-z0-9-\\.]{1,63}:[a-z0-9-\\.]{0,63}:[a-z0-9-\\.]{0,63}:[a-z0-9-\\.]{0,63}",
        "minLength": 1,
        "maxLength": 1024,
    }
    assert list(_positive_string(ctx, schema)) == []


def test_header_alnum_pattern_still_generates(ctx_factory):
    # A purely alphanumeric pattern fits the header restriction, so values must still appear.
    ctx = ctx_factory(location=ParameterLocation.HEADER, generation_modes=[GenerationMode.POSITIVE])
    schema = {"type": "string", "pattern": "[A-Za-z0-9]+", "minLength": 1, "maxLength": 16}
    covered = list(_positive_string(ctx, schema))
    assert covered
    compiled = re.compile(schema["pattern"])
    for value in covered:
        assert isinstance(value.value, str)
        assert compiled.fullmatch(value.value)


def test_query_pattern_requiring_non_alnum_not_skipped(ctx_factory):
    # Query parameters have no alphanumeric-only restriction, so the ARN pattern is satisfiable there.
    ctx = ctx_factory(location=ParameterLocation.QUERY, generation_modes=[GenerationMode.POSITIVE])
    schema = {
        "type": "string",
        "pattern": "arn:[a-z0-9-\\.]{1,63}:[a-z0-9-\\.]{0,63}:[a-z0-9-\\.]{0,63}:[a-z0-9-\\.]{0,63}",
        "minLength": 1,
        "maxLength": 1024,
    }
    covered = list(_positive_string(ctx, schema))
    assert covered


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


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_anyof_oneof_with_items_as_list(negative_ctx, keyword):
    schema = {
        "type": "object",
        "properties": {
            "data": {
                keyword: [
                    {"type": "array", "items": [{"type": "string"}]},
                    {"type": "null"},
                ]
            }
        },
    }
    covered = cover_schema(negative_ctx, schema)
    assert covered
    assert_unique(covered)
    assert_not_conform(covered, schema)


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


def test_merge_with_parent_context_bool_subschema(positive_ctx):
    schema = {
        "type": "object",
        "anyOf": [
            True,
            {"required": ["name"]},
        ],
        "properties": {
            "name": {"type": "string"},
        },
    }
    covered = cover_schema(positive_ctx, schema)
    object_values = [v for v in covered if isinstance(v, dict)]
    assert len(object_values) > 0
    assert_conform(object_values, schema)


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


def test_with_effective_required_break_when_no_extra_fields(positive_ctx):
    # Iteration stops at the first sub-schema whose `required` adds nothing beyond the parent's.
    schema = {
        "type": "object",
        "required": ["name"],
        "anyOf": [
            {"required": ["name"]},
            {"required": ["id"]},
        ],
        "properties": {
            "name": {"type": "string"},
            "id": {"type": "string"},
        },
    }
    covered = cover_schema(positive_ctx, schema)
    assert_conform(covered, schema)
    assert all("name" in v for v in covered if isinstance(v, dict))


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


def test_ref_with_sibling_keywords_does_not_inherit_parent_properties(ctx_factory):
    schema = {
        "type": "object",
        "properties": {
            "config": {
                "oneOf": [
                    {
                        "$ref": "#/x-bundled/schema1",
                        "description": "line config variant",
                    }
                ],
            },
            "extra": {"type": "string"},
        },
        "required": ["config"],
        "x-bundled": {
            "schema1": {
                "type": "object",
                "properties": {"value": {"type": "integer"}},
                "required": ["value"],
            },
        },
    }
    ctx = ctx_factory(root_schema=schema, location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    covered = cover_schema(ctx, schema)
    assert_conform(covered, schema)
    # A sibling `description` on `$ref` does not affect resolution; parent properties stay at the outer level.
    assert covered == [
        {"config": {"value": 0}, "extra": ""},
        {"config": {"value": 0}},
        {"config": {"value": 2**63}, "extra": ""},
        {"config": {"value": 0}, "extra": OVERSIZED},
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


@pytest.mark.parametrize(
    ("schema", "expects_baseline"),
    [
        (
            {
                "type": "array",
                "items": {"type": "object"},
                "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
                "required": ["key", "value"],
            },
            True,
        ),
        (
            {
                "type": ["array", "null"],
                "properties": {"x": {"type": "string"}},
                "required": ["x"],
            },
            True,
        ),
        (
            {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
            False,
        ),
        (
            {
                "type": ["object", "string"],
                "properties": {"x": {"type": "string"}},
                "required": ["x"],
            },
            False,
        ),
    ],
    ids=[
        "outer-array-excludes-object",
        "type-list-excludes-object",
        "type-object-includes-object",
        "type-list-includes-object",
    ],
)
def test_negative_properties_baseline_emission(ctx_factory, schema, expects_baseline):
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
    if expects_baseline:
        assert baselines, f"no baseline emitted: {cases}"
        leaf_negatives = [c for c in cases if isinstance(c, dict) and not inner_validator.is_valid(c) and c != {}]
        assert leaf_negatives, f"per-leaf negatives lost: {cases}"
    else:
        assert baselines == [], f"unexpected baseline: {baselines}"


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "patternProperties": {"^x_": {"type": "string"}}},
        {"type": "array", "propertyNames": {"pattern": "^x_"}},
    ],
    ids=["patternProperties", "propertyNames"],
)
def test_negative_object_keyword_baseline_emission(ctx_factory, schema):
    # The type negative and the baseline each emit `{}` for `type: array`; counting both guards the baseline.
    negative_ctx = ctx_factory(
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    cases = cover_schema(negative_ctx, schema)
    assert cases.count({}) >= 2, f"baseline `{{}}` emission missing: {cases}"


def test_get_properties_resolves_ref_to_implied_object(positive_ctx):
    # Without ref resolution, the nested value would be generated as any JSON value -- often `null`.
    schema = {
        "$defs": {
            "Inner": {
                "properties": {
                    "key": {"type": "string", "example": "myKey"},
                    "value": {"type": "string", "example": "myValue"},
                }
            }
        },
        "type": "object",
        "required": ["nested"],
        "properties": {"nested": {"$ref": "#/$defs/Inner"}},
    }
    positive_ctx.root_schema = schema
    cases = cover_schema(positive_ctx, schema)
    populated = [c for c in cases if isinstance(c, dict) and isinstance(c.get("nested"), dict) and c["nested"]]
    assert populated, f"nested ref-to-object never materialized: {cases}"


def test_get_properties_preserves_required_outside_properties(positive_ctx):
    # Required keys not declared in `properties` must still reach the generated template.
    schema = {
        "$defs": {
            "Inner": {
                "required": ["name"],
                "properties": {"value": {"type": "string"}},
            }
        },
        "type": "object",
        "required": ["nested"],
        "properties": {"nested": {"$ref": "#/$defs/Inner"}},
    }
    positive_ctx.root_schema = schema
    cases = cover_schema(positive_ctx, schema)
    nested_objects = [c["nested"] for c in cases if isinstance(c, dict) and isinstance(c.get("nested"), dict)]
    assert nested_objects, f"no nested object emitted: {cases}"
    assert all("name" in n for n in nested_objects), f"required key dropped: {nested_objects}"


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "integer"}, [2**63]),
        ({"type": "number"}, [2**63]),
        ({"type": "integer", "minimum": 5}, [2**63]),
        ({"type": "integer", "exclusiveMinimum": 5}, [2**63]),
        ({"type": "integer", "multipleOf": 10}, [2**63 + 2]),
        ({"type": "integer", "minimum": 2**64}, []),
        ({"type": "integer", "not": {"minimum": 2**62}}, []),
        ({"type": "integer", "maximum": 10}, []),
        ({"type": "integer", "exclusiveMaximum": 10}, []),
        ({"type": "integer", "enum": [1, 2]}, []),
        ({"type": "integer", "const": 1}, []),
    ],
    ids=[
        "integer",
        "number",
        "minimum",
        "exclusive-minimum",
        "multiple-of",
        "minimum-above-value",
        "not",
        "maximum",
        "exclusive-maximum",
        "enum",
        "const",
    ],
)
def test_large_number_for_unbounded_numbers(ctx_factory, schema, expected):
    ctx = ctx_factory(generation_modes=[GenerationMode.POSITIVE], validator_cls=jsonschema_rs.Draft7Validator)
    assert scenario_values(ctx, schema, CoverageScenario.LARGE_NUMBER) == expected


def test_positive_number_boundary_respects_sibling_not(positive_ctx):
    schema = {"type": "integer", "minimum": 1, "maximum": 65535, "not": {"minimum": 65534, "maximum": 65534}}
    covered = cover_schema(positive_ctx, schema)
    assert_conform(covered, schema)
    assert 65535 in covered


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "number", "minimum": 0, "maximum": 10, "not": {"minimum": 10, "maximum": 10}},
        {"type": "boolean", "not": {"const": False}},
        {"type": ["null", "integer"], "not": {"type": "null"}},
        {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 3, "not": {"maxItems": 1}},
        {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
            "required": ["a"],
            "not": {"required": ["a", "b"]},
        },
        {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
            "not": {"maxProperties": 0},
        },
    ],
    ids=["number", "boolean", "multi-type", "array", "object-required", "object-min-properties"],
)
def test_positive_values_respect_sibling_not(positive_ctx, schema):
    assert_covered_values_conform(positive_ctx, schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "pattern": "[0-9]+", "anyOf": [{"minLength": 2}]},
        {"type": "integer", "minimum": 0, "maximum": 10, "anyOf": [{"multipleOf": 7, "minimum": 7}]},
        {"type": "array", "items": {"type": "integer"}, "anyOf": [{"minItems": 3}]},
        {"type": "boolean", "anyOf": [{"const": True}]},
        {"type": "string", "pattern": "[0-9]+", "oneOf": [{"minLength": 2}]},
        {"type": "array", "items": {"type": "integer"}, "oneOf": [{"minItems": 2}, {"maxItems": 0}]},
    ],
    ids=["string", "number", "array", "boolean", "one-of-string", "one-of-array"],
)
def test_positive_values_respect_sibling_combinators(positive_ctx, schema):
    assert_covered_values_conform(positive_ctx, schema)


def test_negative_pattern_with_min_length_above_max_length_skips_pattern_violation(negative_ctx):
    schema = {"type": "string", "minLength": 1, "maxLength": 0, "pattern": "^[a-z]+$"}
    values = cover_schema(negative_ctx, schema)
    assert values
    assert_not_conform(values, schema)


# Past 2**53 a unit step vanishes in float arithmetic, leaving the "violating" value equal to the bound.
@pytest.mark.parametrize(
    "schema",
    [
        {"minimum": -5.151020255852562e16},
        {"type": "number", "maximum": 1e17},
        {"type": "integer", "maximum": 9996036847180748.0},
    ],
    ids=["untyped-minimum", "number-maximum", "integer-float-written-maximum"],
)
def test_negative_numeric_boundary_steps_past_large_float_bounds(negative_ctx, schema):
    values = cover_schema(negative_ctx, schema)
    assert values
    assert_not_conform(values, schema)


# Servers that read numbers as doubles round integers past 2**53, possibly back onto a valid value.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "integer", "maximum": 2**53},
        {"type": "integer", "exclusiveMaximum": 2**53 + 1},
        {"type": "integer", "minimum": 2**53, "maximum": 2**53},
        {"type": "number", "maximum": 2**53},
        {"type": "integer", "minimum": -(2**53)},
        {"type": "integer", "multipleOf": 2, "minimum": 2**53},
        {"type": "integer", "multipleOf": 2, "maximum": -(2**53)},
        {"type": "integer", "multipleOf": 2, "minimum": 2**53, "maximum": 2**53 + 1000},
        {"type": "integer", "multipleOf": 2, "minimum": 10**400},
    ],
    ids=[
        "maximum",
        "exclusive-maximum",
        "pinned",
        "number-maximum",
        "minimum",
        "multiple-of-minimum",
        "multiple-of-maximum",
        "multiple-of-range",
        "multiple-of-beyond-double-range",
    ],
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


def test_positive_integer_past_exclusive_float_bound_steps_in_integer_arithmetic(ctx_factory):
    schema = {"type": "integer", "exclusiveMinimum": 9996036847180748.0}
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[GenerationMode.POSITIVE])
    assert cover_schema(ctx, schema) == [9996036847180749, 9996036847180750, 2**63]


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
        {
            "allOf": [
                {"type": "object", "properties": {"b": {"type": "null"}}, "additionalProperties": {"type": "boolean"}},
                {"type": "object", "properties": {"b": {"type": "null"}}, "required": ["a"]},
            ]
        },
        {"type": "array", "contains": {"type": "object", "properties": {"x": {"type": "null"}}, "required": ["a"]}},
    ],
    ids=["additional-properties", "pattern-properties", "all-of", "contains"],
)
def test_positive_required_name_outside_properties_takes_its_governing_schema(positive_ctx, schema):
    assert_covered_values_conform(positive_ctx, schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"type": "null"}}, "maxProperties": 0},
        {"type": "object", "properties": {"b": {"type": "null"}}, "required": ["a"], "maxProperties": 1},
    ],
    ids=["no-room-at-all", "required-fills-the-window"],
)
def test_positive_object_keeps_property_sweep_within_max_properties(positive_ctx, schema):
    assert_covered_values_conform(positive_ctx, schema)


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
@pytest.mark.parametrize(
    ("keyword", "bound"),
    [("maximum", 1e10), ("minimum", -1e10), ("maximum", 10000000000), ("maximum", 20000000.0)],
    ids=["maximum", "minimum", "integer-written-maximum", "float32-spacing-two"],
)
def test_negative_float_boundary_survives_float32_narrowing(negative_ctx, keyword, bound):
    schema = {"type": "number", "format": "float", keyword: bound}
    scenario = CoverageScenario.VALUE_ABOVE_MAXIMUM if keyword == "maximum" else CoverageScenario.VALUE_BELOW_MINIMUM
    values = scenario_values(negative_ctx, schema, scenario)
    assert values
    for value in values:
        narrowed = to_float32(float(value))
        assert narrowed > to_float32(bound) if keyword == "maximum" else narrowed < to_float32(bound), value


# Integer bounds step to the next integer inside the type; no value lies past the largest finite float.
@pytest.mark.parametrize(
    ("schema", "above", "below"),
    [
        ({"type": ["integer", "null"], "maximum": 5.5, "minimum": 1.5}, [6], [1]),
        ({"type": "integer", "maximum": 5.5, "minimum": 1.5}, [6], [1]),
        ({"type": "number", "maximum": 2.5, "minimum": 0.5}, [3.5], [-0.5]),
        ({"type": "number", "format": "float", "maximum": 1e10, "minimum": -1e10}, [10000001024.0], [-10000001024.0]),
        ({"type": "number", "format": "float", "minimum": -3.4028234663852886e38}, [], []),
        ({"type": "number", "minimum": -1.7976931348623157e308, "maximum": 1.7976931348623157e308}, [], []),
    ],
    ids=["integer-union", "integer", "number", "float32", "float32-lowest", "float64-extremes"],
)
def test_negative_numeric_bound_values(ctx_factory, schema, above, below):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    assert scenario_values(ctx, schema, CoverageScenario.VALUE_ABOVE_MAXIMUM) == above
    assert scenario_values(ctx, schema, CoverageScenario.VALUE_BELOW_MINIMUM) == below


# `minProperties` only constrains objects; a negative built without pinning the type may be a valid non-object.
@pytest.mark.parametrize("schema", [{"minProperties": 2}, {"minProperties": 2, "properties": {"a": {"type": "null"}}}])
def test_negative_min_properties_without_type_stays_an_object(negative_ctx, schema):
    values = scenario_values(negative_ctx, schema, CoverageScenario.OBJECT_BELOW_MIN_PROPERTIES)
    assert values
    assert_not_conform(values, schema)


# Past the generation buffer there is no object worth building, let alone one key per unit of `maxProperties`.
def test_negative_max_properties_past_the_buffer_is_skipped(negative_ctx):
    schema = {"type": "object", "maxProperties": 40_000}
    scenarios = {generated.scenario for generated in cover_schema_iter(negative_ctx, schema)}
    assert CoverageScenario.OBJECT_ABOVE_MAX_PROPERTIES not in scenarios


# Draft 4 reads `1.0` as a number, not an integer, so an integer's boundary value must be written as one.
@pytest.mark.parametrize(
    "schema",
    [{"type": "integer", "minimum": -5.151020255852562e16}, {"type": "integer", "maximum": 7.0}],
    ids=["float-written-minimum", "float-written-maximum"],
)
def test_positive_integer_boundaries_are_integers(positive_ctx, schema):
    values = cover_schema(positive_ctx, schema)
    assert values and all(isinstance(value, int) for value in values), values


# A minimum size past the buffer excludes its type, combinator or not; the other types stay (long strings are padded).
@pytest.mark.parametrize(
    ("schema", "expected_types"),
    [
        ({"minItems": 32769, "anyOf": [{"type": "string"}, {"type": "array"}]}, {str}),
        ({"minProperties": 32769, "anyOf": [{"type": "integer"}, {"type": "object"}]}, {int}),
        ({"minLength": 40000, "anyOf": [{"type": "integer"}, {"type": "string"}]}, {int, str}),
        ({"type": "array", "minItems": 32769, "anyOf": [{}]}, set()),
        (
            {
                "type": "object",
                "properties": {
                    "o": {
                        "type": "object",
                        "anyOf": [{}],
                        "properties": {"p": {"type": "array", "minItems": 32769}},
                        "required": ["p"],
                    }
                },
                "required": ["o"],
            },
            set(),
        ),
    ],
    ids=["items", "properties", "length", "typed-array", "built-whole"],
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
        {"maxProperties": 0, "minProperties": 65},
        {"type": "object", "maxProperties": 3, "minProperties": 65},
        {"minProperties": 65, "maximum": 0},
    ],
    ids=["untyped-items", "typed-items", "untyped-properties", "typed-properties", "untyped-properties-only"],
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
        ({"minItems": 33915}, set()),
        ({"type": "array", "items": {"type": "null"}, "minItems": 100000}, set()),
    ],
    ids=["undeclared-items", "untyped", "untyped-past-the-buffer", "declared-items-past-the-buffer"],
)
def test_positive_array_min_items_is_filled_within_the_buffer(positive_ctx, schema, lengths):
    arrays = [value for value in cover_schema(positive_ctx, schema) if isinstance(value, list)]
    assert {len(value) for value in arrays} == lengths
    assert_conform(arrays, schema)


# A value the operation's draft rejects must not slip through because a newer draft cannot read the schema at all.
def test_positive_enum_values_are_checked_by_the_operation_draft(positive_ctx):
    schema = {"enum": [[]], "minItems": 1, "minimum": 0, "exclusiveMinimum": True}
    assert cover_schema(positive_ctx, schema) == []


# Past the generation buffer there is no object worth building, in either direction.
@pytest.mark.parametrize("mode", list(GenerationMode))
def test_min_properties_past_the_buffer_is_skipped(ctx_factory, mode):
    schema = {"type": "object", "minProperties": 40_000}
    scenarios = {generated.scenario for generated in cover_schema_iter(ctx_factory(generation_modes=[mode]), schema)}
    assert not scenarios & {CoverageScenario.VALID_OBJECT, CoverageScenario.OBJECT_BELOW_MIN_PROPERTIES}


# One drawn value under synthesized names fills a large `minProperties`; declared names keep their own schemas.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "minProperties": 1000},
        {"type": "object", "minProperties": 1000, "additionalProperties": {"type": "integer"}},
        {
            "type": "object",
            "minProperties": 1000,
            "properties": {"x": {"type": "integer"}, "y": {"type": "string"}},
            "required": ["y"],
        },
    ],
    ids=["free", "typed-additional", "declared-names"],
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
        {"type": "number", "minimum": 1e30, "multipleOf": 3.0},
        {"type": "number", "exclusiveMinimum": 1e30, "multipleOf": 0.5},
        {"type": "number", "exclusiveMaximum": -1e30, "multipleOf": 0.3},
        {"type": "number", "minimum": 2**60, "maximum": 2**61, "multipleOf": 1 / 3},
        {"type": "number", "maximum": -1.7976931348623157e308, "multipleOf": 0.5},
        {"type": "number", "minimum": 1.7976931348623157e308, "multipleOf": 0.5},
        {"type": "number", "maximum": -1.7976931348623157e308, "multipleOf": 0.1},
    ],
    ids=[
        "maximum",
        "minimum",
        "exclusive-minimum-half-step",
        "exclusive-maximum-decimal-step",
        "no-float-nearby",
        "maximum-at-largest-float",
        "minimum-at-largest-float",
        "maximum-at-largest-float-decimal-step",
    ],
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
        ({"type": "integer", "minimum": 5.151020255852562e16}, GenerationMode.POSITIVE),
        ({"type": "integer", "exclusiveMaximum": -5.151020255852562e16}, GenerationMode.POSITIVE),
        ({"type": "integer", "minimum": -5.151020255852562e16}, GenerationMode.NEGATIVE),
        (
            {"type": "integer", "minimum": -5.151020255852562e16, "exclusiveMinimum": -5.151020255852562e16},
            GenerationMode.POSITIVE,
        ),
        (
            {"type": "integer", "maximum": 5.151020255852562e16, "exclusiveMaximum": 5.151020255852562e16},
            GenerationMode.POSITIVE,
        ),
    ],
    ids=["maximum", "minimum", "exclusive-maximum", "negative-minimum", "both-minimums", "both-maximums"],
)
def test_integer_steps_past_float_bounds_follow_the_exact_value(ctx_factory, schema, mode):
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[mode])
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert values
    for value in values:
        assert validator.is_valid(value) == (mode == GenerationMode.POSITIVE), value


# A multiple sits inside a pinned float bound only when both are read the way the validator reads them.
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"type": "number", "minimum": -5.151020255852562e16, "maximum": -5.151020255852562e16, "multipleOf": 2},
            [-51510202558525616],
        ),
        (
            {"type": "number", "minimum": 5.151020255852562e16, "maximum": 5.151020255852562e16, "multipleOf": 2},
            [51510202558525616],
        ),
        (
            {"type": "number", "minimum": -5.151020255852562e16, "maximum": -5.151020255852562e16, "multipleOf": 100},
            [],
        ),
    ],
    ids=["negative", "positive", "no-multiple-fits"],
)
def test_positive_number_multiple_within_pinned_float_bounds(ctx_factory, schema, expected):
    ctx = ctx_factory(validator_cls=jsonschema_rs.Draft202012Validator, generation_modes=[GenerationMode.POSITIVE])
    assert cover_schema(ctx, schema) == expected


# A property's bound is read the same way whether the template or the boundary sweep builds the value.
def test_positive_object_template_steps_float_bounds_like_the_validator(positive_ctx):
    schema = {"type": "object", "properties": {"a": {"type": "integer", "maximum": -5.151020255852562e16}}}
    validator = jsonschema_rs.Draft4Validator(schema)
    for value in cover_schema(positive_ctx, schema):
        validator.validate(value)


# A branch value is still checked against the parent's keywords in the operation's draft, where `0.0` is no integer.
def test_positive_branch_values_respect_parent_type_in_the_operation_draft(ctx_factory):
    schema = {"type": "integer", "anyOf": [{"anyOf": [{"type": "number", "example": None, "default": None}]}]}
    validator = jsonschema_rs.Draft4Validator(schema)
    for value in cover_schema(
        ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE]), schema
    ):
        validator.validate(value)


# A non-integer float only violates `integer` when `number` is not also allowed.
def test_negative_type_for_number_and_integer_union_emits_no_number(negative_ctx):
    schema = {"type": ["number", "integer"], "minimum": 0.0, "maximum": 1.0}
    values = scenario_values(negative_ctx, schema, CoverageScenario.INCORRECT_TYPE)
    assert values
    assert not any(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values), values


def test_negative_pattern_with_min_length_past_the_buffer_is_skipped(negative_ctx):
    schema = {"type": "string", "minLength": 57341, "pattern": "^a"}
    values = cover_schema(negative_ctx, schema)
    assert values
    assert_not_conform(values, schema)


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


def test_negative_boundary_past_the_largest_float_is_skipped(negative_ctx):
    schema = {"maximum": 1.7976931348623157e308}
    assert inf not in cover_schema(negative_ctx, schema)


def test_positive_string_with_min_length_above_max_length_emits_nothing(positive_ctx):
    assert cover_schema(positive_ctx, {"type": "string", "minLength": 1, "maxLength": 0}) == []


def test_positive_object_drops_optional_string_with_an_empty_length_window(positive_ctx):
    schema = {"type": "object", "properties": {"a": {"type": "string", "minLength": 1, "maxLength": 0}}}
    assert cover_schema(positive_ctx, schema) == [{}]


@pytest.mark.parametrize("location", [ParameterLocation.QUERY, ParameterLocation.PATH])
def test_negative_boolean_not_coercible_wire_value(ctx_factory, location):
    # Lenient parsers read 0/1/true/false as booleans, so those wire values are no type violations.
    negative_ctx = ctx_factory(location=location, generation_modes=[GenerationMode.NEGATIVE])
    schema = {"type": "boolean", "default": False}
    values = scenario_values(negative_ctx, schema, CoverageScenario.INCORRECT_TYPE)

    coercible = {"0", "1", "true", "false"}
    rendered = {str(value).lower() for value in values}
    assert not (rendered & coercible), f"Boolean-coercible negatives generated: {values}"


@pytest.mark.parametrize(
    ("validator_cls", "should_generate"),
    [
        (jsonschema_rs.Draft4Validator, False),
        (jsonschema_rs.Draft202012Validator, True),
    ],
)
def test_hostname_negative_format_respects_validator_draft(ctx_factory, validator_cls, should_generate):
    # `XN--9krT00a` is valid in Draft 4 but invalid in Draft 2020-12; `const` pins it as the only draw.
    schema = {"type": "string", "format": "hostname", "const": "XN--9krT00a"}
    ctx = ctx_factory(root_schema=schema, generation_modes=[GenerationMode.NEGATIVE], validator_cls=validator_cls)

    generator = _negative_format(ctx, schema, "hostname")

    if should_generate:
        assert next(generator).value == "XN--9krT00a"
    else:
        with pytest.raises(Unsatisfiable):
            next(generator)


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


@pytest.mark.parametrize(
    ("types", "expected_kind"),
    [(["string", "number", "null"], (int, float)), (["string", "integer", "null"], int)],
    ids=["number", "integer"],
)
def test_multi_type_union_yields_numeric_branch(ctx_factory, types, expected_kind):
    # Numeric branch of a multi-type union must produce a numeric value, not a string drawn from a sibling branch.
    ctx = ctx_factory(
        generation_modes=[GenerationMode.POSITIVE],
        is_required=False,
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    values = cover_schema(ctx, {"type": types})
    assert any(isinstance(v, expected_kind) and not isinstance(v, bool) for v in values), values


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


@pytest.mark.parametrize(
    ("keyword", "bound"),
    [
        ("exclusiveMinimum", 0),
        ("exclusiveMinimum", 1.0),
        ("exclusiveMaximum", 1.0),
        ("exclusiveMinimum", 0.1),
        ("exclusiveMaximum", 16777217),
    ],
    ids=["min-zero", "min-representable", "max-representable", "min-rounds-up", "max-rounds-down"],
)
def test_float_format_boundary_strictly_satisfies_bound(positive_ctx, keyword, bound):
    # The emitted boundary value must still satisfy the exclusive bound after a server narrows it to float32.
    schema = {"type": "number", "format": "float", keyword: bound}
    values = cover_schema(positive_ctx, schema)
    assert values, schema
    for value in values:
        narrowed = to_float32(float(value))
        if keyword == "exclusiveMinimum":
            assert narrowed > bound, (value, narrowed)
        else:
            assert narrowed < bound, (value, narrowed)


@pytest.mark.parametrize("bound", [1e39, 10**1000], ids=["float", "integer"])
def test_float_format_bound_outside_single_precision_range_does_not_crash(positive_ctx, bound):
    schema = {"type": "number", "format": "float", "exclusiveMaximum": bound}
    assert cover_schema(positive_ctx, schema) == [3.4028234663852886e38]


def test_float_format_unsatisfiable_bound_emits_nothing(positive_ctx):
    # No finite float32 exceeds 10**1000, so there is no representable positive value to emit.
    schema = {"type": "number", "format": "float", "exclusiveMinimum": 10**1000}
    assert cover_schema(positive_ctx, schema) == []


@pytest.mark.parametrize("key", ["example", "examples", "default"])
def test_float_format_collapsing_example_not_emitted(positive_ctx, key):
    # A user value valid as float64 but collapsing to 0 in float32 must not be emitted as positive.
    value = [5e-324] if key == "examples" else 5e-324
    schema = {"type": "number", "format": "float", "exclusiveMinimum": 0, key: value}
    values = cover_schema(positive_ctx, schema)
    assert values and all(to_float32(float(v)) > 0 for v in values), values


def test_float_format_representable_example_still_emitted(positive_ctx):
    schema = {"type": "number", "format": "float", "exclusiveMinimum": 0, "example": 1000}
    assert 1000 in cover_schema(positive_ctx, schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"allOf": [{"type": "string", "pattern": "^a"}, {"type": "string", "pattern": "b$"}]},
        {"allOf": [{"type": "string", "pattern": "^a"}, {"pattern": "b$"}, {"pattern": "c"}]},
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
            "allOf": [{"properties": {"a": {"pattern": "^x"}}}, {"properties": {"a": {"pattern": "y$"}}}],
        },
    ],
    ids=["two-patterns", "three-patterns", "outer-properties"],
)
def test_satisfiable_allof_without_a_flat_form_still_emits_positive_values(positive_ctx, schema):
    # Two `pattern`s have no single combined form, yet the schema must stay in coverage.
    values = cover_schema(positive_ctx, schema)
    assert values, schema
    validator = make_validator_for(schema)
    for value in values:
        assert validator.is_valid(value), value


@pytest.mark.parametrize(
    "conditional",
    [
        {"if": {"minLength": 3}, "then": {"pattern": "\\p{L}"}},
        {"if": {"minLength": 3}, "then": {"pattern": "\\p{L}"}, "else": {"maxLength": 9}},
    ],
    ids=["then", "then-else"],
)
def test_negative_format_around_a_conditional_the_engine_cannot_follow(ctx_factory, conditional):
    # `\p{L}` has no Python equivalent; without the guard, draws use a wider schema and the validator drops the excess.
    schema = {"type": "string", "format": "date", "minLength": 1, **conditional}
    ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE], validator_cls=jsonschema_rs.Draft202012Validator)
    scenarios = {value.scenario for value in cover_schema_iter(ctx, schema)}
    assert CoverageScenario.INVALID_FORMAT in scenarios, scenarios


@pytest.mark.parametrize(
    "schema",
    [
        {"if": {"type": "string"}, "else": {"type": "integer"}},
        {"if": {"enum": []}, "else": {"type": "string"}},
        {"if": {"type": "string"}, "then": {"minLength": 2}, "else": False},
    ],
    ids=["else-type", "else-always", "else-false"],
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


@pytest.mark.parametrize("hint", ["example", "default"], ids=["example", "default"])
def test_property_hint_pinned_under_draft4(ctx_factory, hint):
    # Draft 4 has no `const`, so pinning a hint with one leaves the property free to draw anything.
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"default": {"type": "boolean", hint: True}, "other": {"type": "string"}},
    }
    ctx = ctx_factory(location=ParameterLocation.BODY, validator_cls=jsonschema_rs.Draft4Validator)
    validator = jsonschema_rs.Draft4Validator(schema)
    values = [
        value.value for value in cover_schema_iter(ctx, schema) if value.generation_mode == GenerationMode.POSITIVE
    ]
    assert values and all(validator.is_valid(value) for value in values), values


def test_all_of_keeps_the_tightest_upper_bound(positive_ctx):
    schema = {"allOf": [{"type": "string", "maxLength": 5}, {"maxLength": 3}]}
    values = cover_schema(positive_ctx, schema)
    assert values and all(len(value) <= 3 for value in values), values


@pytest.mark.parametrize(
    "schema",
    [
        {"allOf": [{"allOf": [{"type": "string", "pattern": "^a"}, {"pattern": "b$"}]}]},
        {"allOf": [{"allOf": [{"type": "string", "pattern": "^a"}, {"pattern": "b$"}]}, {"type": "string"}]},
    ],
    ids=["sole-branch", "beside-a-sibling"],
)
def test_nested_all_of_without_a_flat_form_emits_a_conforming_value(positive_ctx, schema):
    values = cover_schema(positive_ctx, schema)
    assert values and all(value.startswith("a") and value.endswith("b") for value in values), values


def test_all_of_patterns_no_string_matches_at_once_emits_nothing(positive_ctx):
    assert cover_schema(positive_ctx, {"allOf": [{"type": "string", "pattern": "^a"}, {"pattern": "^b"}]}) == []


def test_all_of_with_a_boolean_branch_emits_a_conforming_value(positive_ctx):
    values = cover_schema(positive_ctx, {"allOf": [{"type": "string"}, True]})
    assert values and all(isinstance(value, str) for value in values), values


# `integer` and `number` overlap, so a branch pair listing them still allows every integer.
@pytest.mark.parametrize(
    "branches",
    [
        [{"type": "integer"}, {"type": "number"}],
        [{"type": "number"}, {"type": "integer"}],
        [{"type": "integer"}, {"type": ["number", "string"]}],
    ],
    ids=["integer-number", "number-integer", "integer-number-union"],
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
        ({"allOf": "nope"}, []),
        ({"allOf": [{"enum": [1, 2]}, {"enum": 5}]}, [1, 2]),
    ],
    ids=["all-of-not-a-list", "all-of-a-single-key-dict", "all-of-a-string", "enum-not-a-list"],
)
def test_malformed_all_of_covers_only_what_parses(positive_ctx, schema, expected):
    # Real documents contain these shapes; the walk keeps going instead of taking the run down.
    assert cover_schema(positive_ctx, schema) == expected


@pytest.mark.parametrize(
    "extra",
    [{}, {"not": {"maxLength": 2}}],
    ids=["plain", "with-not"],
)
def test_negative_format_without_a_buildable_base(ctx_factory, extra):
    # Without `format` the pattern has no Python form, so no violation is drawn, and widening past `not` adds none.
    schema = {"type": "string", "format": "date", "pattern": "\\p{Tibetan}", **extra}
    ctx = ctx_factory(generation_modes=[GenerationMode.NEGATIVE], validator_cls=jsonschema_rs.Draft202012Validator)
    scenarios = {value.scenario for value in cover_schema_iter(ctx, schema)}
    assert CoverageScenario.INVALID_FORMAT not in scenarios, scenarios


@pytest.mark.parametrize(
    "items_hint",
    [{"example": {"id": "X"}}, {"examples": [{"id": "X"}]}, {"default": {"id": "X"}}],
    ids=["example", "examples", "default"],
)
def test_array_items_spec_hint_seeds_generated_array(positive_ctx, items_hint):
    # Array elements draw from `items`-level spec hints.
    items = {"type": "object", "properties": {"id": {"type": "string"}}, **items_hint}
    assert positive_ctx.generate_from_schema({"type": "array", "items": items, "minItems": 1}) == [{"id": "X"}]


@pytest.mark.parametrize(
    "hint_extra",
    [
        {"example": {"id": "X", "ro": "v"}},
        {"examples": [{"id": "X", "ro": "v"}]},
        {"default": {"id": "X", "ro": "v"}},
    ],
    ids=["example", "examples", "default"],
)
def test_spec_hint_recovers_after_dropping_readonly_stripped_keys(positive_ctx, hint_extra):
    # Examples containing `readOnly` keys (forbidden in request schemas) must still seed generation after dropping them.
    schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "ro": {"not": {}}},
        **hint_extra,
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


@pytest.mark.parametrize(
    "schema",
    [{"$ref": "#/definitions/Node"}, {"oneOf": [{"$ref": "#/definitions/Node"}, {"type": "null"}]}],
    ids=["reference", "one-of-branch"],
)
def test_suspended_walk_leaves_other_walks_unchanged(ctx_factory, schema):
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


def test_boundary_length_string_at_the_drawable_limit(positive_ctx):
    # An off-by-one in the guard drops the maximum-length case for the whole band.
    schema = {"type": "string", "pattern": "^[a-z]+$", "maxLength": MAX_GENERATED_PATTERN_MATCH_LENGTH}

    assert MAX_GENERATED_PATTERN_MATCH_LENGTH in {len(value.value) for value in cover_schema_iter(positive_ctx, schema)}


def test_maximum_items_array_of_costly_elements(positive_ctx):
    # Drawing every element as a pattern match outruns the budget and comes back empty.
    size = MAX_DRAWN_ARRAY_ITEMS * 4
    schema = {"type": "array", "items": {"type": "string", "pattern": UUID_PATTERN}, "maxItems": size}

    assert size in {len(value.value) for value in cover_schema_iter(positive_ctx, schema)}


def test_maximum_items_array_of_costly_elements_stays_valid(positive_ctx):
    size = MAX_DRAWN_ARRAY_ITEMS * 4
    schema = {"type": "array", "items": {"type": "string", "pattern": UUID_PATTERN}, "maxItems": size}
    validator = make_validator_for(schema)
    values = list(cover_schema_iter(positive_ctx, schema))

    assert values
    for value in values:
        assert validator.is_valid(value.value), value.value[:3]


def test_maximum_items_array_at_the_drawn_limit(positive_ctx):
    # An off-by-one in the threshold drops the maximum-items case for arrays right at it.
    schema = {"type": "array", "items": {"type": "integer"}, "maxItems": MAX_DRAWN_ARRAY_ITEMS}

    assert MAX_DRAWN_ARRAY_ITEMS in {len(value.value) for value in cover_schema_iter(positive_ctx, schema)}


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
        ({"type": "array", "maxItems": 1}, [[], [None]]),
        ({"type": "array", "maxItems": 2}, [[], [None, None], [None]]),
        ({"type": "array", "minItems": 1, "maxItems": 2}, [[None], [None, None]]),
        (
            {"type": "array", "uniqueItems": True, "maxItems": 2, "items": {"enum": ["a", "b", "c"]}},
            [["a"], [], ["a", "b"], ["b"], ["c"]],
        ),
        (
            {"type": "array", "prefixItems": [{"const": "a"}], "items": {"type": "boolean"}, "maxItems": 2},
            [["a", True], [], ["a", False], ["a"]],
        ),
    ],
    ids=["min-contains", "contains", "max-one", "max-two", "min-max", "unique-enum", "prefix-items"],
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
                "properties": {"a": {"type": "boolean"}},
                "examples": [{"a": True}],
                "default": {"a": True},
            },
            [{"a": True}, {}, {"a": False}],
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "boolean"}},
                "required": ["a"],
                "maxProperties": 1,
                "additionalProperties": {"type": "null"},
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
    ids=[
        "min-properties",
        "max-properties",
        "default-among-examples",
        "no-room-for-additional",
        "property-names",
        "array-without-valid-items",
    ],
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
        ({"type": "string", "default": "d"}, "d"),
        ({"type": "string", "examples": ["e1", "e2"]}, "e1"),
        ({"type": "string", "format": "date", "default": "nope", "examples": ["bad", "2020-01-02"]}, "2020-01-02"),
        ({"type": "string", "format": "date", "example": "nope"}, "2000-01-01"),
        ({"type": "string", "format": "date", "default": "nope"}, "2000-01-01"),
        ({"type": "string", "format": "date", "examples": ["nope"]}, "2000-01-01"),
        ({"type": "object", "properties": {"b": {"type": "integer"}}}, {"b": 0}),
        ({"properties": {"b": {"type": "integer"}, "c": {"not": {}}}}, {"b": 0}),
    ],
    ids=[
        "example",
        "default",
        "examples",
        "valid-example-among-invalid",
        "invalid-example",
        "invalid-default",
        "invalid-examples",
        "nested-object",
        "implied-object",
    ],
)
def test_positive_object_template_from_property_hints(ctx_factory, property_schema, expected):
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.POSITIVE])
    schema = {"type": "object", "properties": {"a": property_schema}, "required": ["a"]}
    assert next(cover_schema_iter(ctx, schema)).value == {"a": expected}


def test_unique_items_array_is_not_filled_by_repetition(positive_ctx):
    # Repeating one element would duplicate it, which `uniqueItems` forbids.
    size = MAX_DRAWN_ARRAY_ITEMS * 4
    schema = {"type": "array", "items": {"type": "integer"}, "maxItems": size, "uniqueItems": True}

    values = [value.value for value in cover_schema_iter(positive_ctx, schema)]

    assert size in {len(value) for value in values}
    for value in values:
        assert len(set(value)) == len(value), value[:3]


# Draft 4 reads `1.0` as a number; a spec-provided value is still checked by the operation's draft.
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "integer", "example": 1.0},
        {"type": "integer", "default": 2.0},
        {"type": "integer", "enum": [1.0, 2]},
        {"type": "object", "properties": {"a": {"type": "integer", "example": 1.0}}},
        {"type": "array", "items": {"type": "integer"}, "example": [1.0]},
    ],
    ids=["example", "default", "enum", "nested-example", "array-example"],
)
def test_positive_spec_values_are_checked_by_the_operation_draft(positive_ctx, schema):
    validator = jsonschema_rs.Draft4Validator(schema)
    values = cover_schema(positive_ctx, schema)
    assert values
    for value in values:
        validator.validate(value)


@pytest.mark.parametrize("name", ["plain", "then", "else", "not", "if", "const"])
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
        ({"oneOf": [{"type": "boolean"}], "anyOf": [{"type": "null"}]}, {"not": {}}),
        (
            {"type": "integer", "minimum": 5, "anyOf": [{"type": "string"}, {"multipleOf": 3}]},
            {"type": "integer", "minimum": 5, "multipleOf": 3},
        ),
        ({"type": "string", "pattern": "^[a-z]+$", "anyOf": [{"type": "null"}]}, {"not": {}}),
        ({"allOf": [{"type": "array", "items": {"type": "string"}}], "anyOf": [{"type": "null"}]}, {"not": {}}),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string", "pattern": "^[a-z]+$", "anyOf": [{"type": "null"}]}},
            },
            {"type": "object", "properties": {"a": {"not": {}}}},
        ),
    ],
    ids=[
        "oneOf-beside-allOf",
        "oneOf-beside-anyOf",
        "type-beside-anyOf",
        "pattern-beside-anyOf",
        "allOf-beside-anyOf",
        "nested-pattern-beside-anyOf",
    ],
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
        ({"const": 1, "anyOf": [{"const": 1.0}]}, [1]),
    ],
    ids=["bool-vs-number", "enum-overlap", "int-vs-float"],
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


def test_negative_prefix_items_covered_for_raw_keyword(ctx_factory):
    schema = {"type": "array", "prefixItems": [{"type": "integer"}], "minItems": 1}
    ctx = ctx_factory(
        root_schema=schema,
        location=ParameterLocation.BODY,
        generation_modes=[GenerationMode.NEGATIVE],
        validator_cls=jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator(schema)
    values = cover_schema(ctx, schema)
    assert any(isinstance(value, list) and value for value in values), values
    for value in values:
        assert not validator.is_valid(value), value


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


def test_invalid_enum_values_cover_every_position(negative_ctx):
    schema = {"type": "object", "properties": {f"key{idx}": {"enum": ["a", "b"]} for idx in range(40)}}
    values = [
        value.value
        for value in cover_schema_iter(negative_ctx, schema)
        if value.scenario == CoverageScenario.INVALID_ENUM_VALUE
    ]
    invalid_keys = [key for value in values for key, item in value.items() if item not in ("a", "b")]
    assert sorted(invalid_keys) == sorted(schema["properties"])


def test_array_above_max_items_holds_separate_equal_items(negative_ctx):
    schema = {
        "type": "array",
        "maxItems": 3,
        "items": {"type": "object", "required": ["op"], "properties": {"op": {"type": "string"}}},
    }
    oversized = [
        value.value
        for value in cover_schema_iter(negative_ctx, schema)
        if value.scenario == CoverageScenario.ARRAY_ABOVE_MAX_ITEMS
    ]

    assert len(oversized) == 1
    assert len(oversized[0]) == 4
    assert all(item == oversized[0][0] and item is not oversized[0][0] for item in oversized[0][1:])


def test_one_of_negative_is_not_valid_for_a_sibling_under_a_newer_draft(ctx_factory):
    # Draft 4 ignores `prefixItems`, so the sibling rejects `["x"]` under it and accepts it under 2020-12.
    schema = {
        "oneOf": [
            {
                "type": "object",
                "required": ["op", "args"],
                "properties": {
                    "op": {"enum": ["casei"]},
                    "args": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                },
            },
            {
                "type": "object",
                "required": ["op", "args"],
                "properties": {
                    "op": {"type": "string", "not": {"enum": ["casei"]}},
                    "args": {"type": "array", "prefixItems": [{"type": "string"}], "items": {"not": {}}},
                },
            },
        ]
    }
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE], root_schema=schema)
    validators = [jsonschema_rs.Draft4Validator(schema), jsonschema_rs.Draft202012Validator(schema)]

    values = cover_schema(ctx, schema)

    assert values
    assert [value for value in values if any(validator.is_valid(value) for validator in validators)] == []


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


# Draws keep repeating small scalars, so a large `minItems` of distinct ones takes more draws than `minItems` alone.
def test_positive_unique_uuid_array_with_a_large_min_items(ctx_factory):
    schema = {"type": "array", "items": {"type": "string", "format": "uuid"}, "uniqueItems": True, "minItems": 1000}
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
@pytest.mark.parametrize("unique", [True, False], ids=["unique", "repeated"])
def test_positive_array_with_a_large_min_items_keeps_prefix_items(ctx_factory, unique):
    schema = {
        "type": "array",
        "prefixItems": [{"type": "string"}],
        "items": {"type": "integer"},
        "uniqueItems": unique,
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
        ({"if": {"minProperties": 100}, "then": {"maxProperties": 50}}, False),
    ],
    ids=["unevaluated-schema", "if-then", "unevaluated-false", "if-then-contradiction"],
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
        ({"unevaluatedProperties": False, "patternProperties": {"^id$": {"type": "integer"}}}, True),
        ({"unevaluatedProperties": False, "additionalProperties": {"type": "integer"}}, True),
        ({"unevaluatedProperties": {"type": "integer"}, "allOf": [{"properties": {"id": {"type": "string"}}}]}, True),
        (
            {
                "unevaluatedProperties": {"type": "integer"},
                "if": {"required": ["id"]},
                "then": {"properties": {"id": {"type": "string"}}},
            },
            True,
        ),
    ],
    ids=["schema", "false", "pattern", "additional-properties", "declared-in-all-of", "declared-in-then"],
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
            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            {"properties": {"name": {"type": "string"}}, "unevaluatedProperties": False},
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
            {"properties": {"name": {"type": "string"}}, "unevaluatedProperties": False},
            lambda schema: {"allOf": [schema]},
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
        "required-in-target",
        "items",
        "items-in-property",
        "in-all-of",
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


# A closed branch forbids the name another branch requires, so no object satisfies the `allOf`.
def test_all_of_closed_branch_conflicting_with_required_emits_nothing(positive_ctx):
    schema = {
        "allOf": [
            {"type": "object", "properties": {"b": {"type": "null"}}, "additionalProperties": False},
            {"type": "object", "properties": {"a": {"type": "null"}}, "required": ["a"]},
        ]
    }
    assert cover_schema(positive_ctx, schema) == []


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


# A `$ref` target that only allows `null` caps a unique array at one element.
def test_positive_unique_array_bounded_by_item_domain(ctx_factory):
    schema = {
        "type": "array",
        "items": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/A"},
        "minItems": 0,
        "uniqueItems": True,
        "maxItems": 2,
        BUNDLE_STORAGE_KEY: {"A": {"type": "null"}},
    }
    ctx = ctx_factory(root_schema=schema, generation_modes=[GenerationMode.POSITIVE])
    values = cover_schema(ctx, schema)
    assert values, schema
    assert_conform(values, schema)


# A combinator beside a large `minItems` can still narrow the elements, so the array is checked against it.
@pytest.mark.parametrize("combinator", ["oneOf", "anyOf", "allOf"])
def test_negative_unique_array_one_short_of_a_large_min_items_beside_a_combinator(ctx_factory, combinator):
    schema = {"type": "array", "minItems": 500, "uniqueItems": True, combinator: [{}]}
    ctx = ctx_factory(location=ParameterLocation.BODY, generation_modes=[GenerationMode.NEGATIVE])
    without_min_items = jsonschema_rs.Draft4Validator({**schema, "minItems": 0})
    below = [
        generated.value
        for generated in cover_schema_iter(ctx, schema)
        if generated.scenario == CoverageScenario.ARRAY_BELOW_MIN_ITEMS
    ]
    assert [(len(value), without_min_items.is_valid(value)) for value in below] == [(499, True)]
