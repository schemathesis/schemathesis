"""Benchmarks for the coverage phase."""

import pytest
from jsonschema_rs import Draft202012Validator

from schemathesis.core.jsonschema.patterns import update_quantifier
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation.hypothesis import setup
from schemathesis.specs.openapi._caches import clear_all
from schemathesis.specs.openapi.coverage._schema import CoverageContext, cover_schema_iter
from schemathesis.specs.openapi.formats import get_default_format_strategies

setup()

CONTEXTS = [
    CoverageContext(
        root_schema={},
        location=ParameterLocation.BODY,
        media_type=("application", "json"),
        is_required=True,
        custom_formats={},
        validator_cls=Draft202012Validator,
        update_pattern=update_quantifier,
    ).with_positive(),
    CoverageContext(
        root_schema={},
        location=ParameterLocation.BODY,
        media_type=("application", "json"),
        is_required=True,
        custom_formats={},
        validator_cls=Draft202012Validator,
        update_pattern=update_quantifier,
    ).with_negative(),
]

BASIC_TYPES = [
    {"type": "string"},
    {"type": "integer"},
    {"type": "number"},
    {"type": "boolean"},
    {"type": "null"},
]

STRING_CONSTRAINTS = [
    {"type": "string", "minLength": 5},
    {"type": "string", "maxLength": 10},
    {"type": "string", "pattern": "^[a-z]+$"},
    {"type": "string", "format": "email"},
]

EMAIL_PATTERN = (
    r"^[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?$"
)

PATTERN_WITH_LENGTH_CONSTRAINTS = [
    {"type": "string", "pattern": "^[a-z]+$", "minLength": 3, "maxLength": 10},
    {"type": "string", "pattern": r"^\w{2,4}:\d{3,5}:[A-F]{1,2}$", "minLength": 10, "maxLength": 10},
    {"type": "string", "format": "email", "pattern": EMAIL_PATTERN, "maxLength": 254},
]

# The built-in generators, so the length windows below are measured against a real format driver.
FORMAT_CONTEXT = CoverageContext(
    root_schema={},
    location=ParameterLocation.BODY,
    media_type=("application", "json"),
    is_required=True,
    custom_formats=get_default_format_strategies(),
    validator_cls=Draft202012Validator,
    update_pattern=update_quantifier,
).with_positive()

FORMAT_WITH_LENGTH_CONSTRAINTS = [
    {"type": "string", "format": "uuid", "minLength": 1},
    {"type": "string", "format": "email", "maxLength": 255},
    {"type": "string", "format": "uri", "minLength": 1, "maxLength": 2083},
    {"type": "string", "format": "email", "pattern": r"^[^@]+@[^@]+\.[^@]+$", "maxLength": 254},
    {"type": "string", "format": "email", "pattern": EMAIL_PATTERN, "maxLength": 254},
]

NUMBER_CONSTRAINTS = [
    {"type": "number", "minimum": 0, "maximum": 100},
    {"type": "integer", "multipleOf": 5},
    {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
]

ARRAY_CONSTRAINTS = [
    {"type": "array", "items": {"type": "string"}},
    {"type": "array", "minItems": 2, "maxItems": 5},
    {"type": "array", "uniqueItems": True},
]

OBJECT_CONSTRAINTS = [
    {"type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}},
    {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
    {"type": "object", "additionalProperties": False, "properties": {"key": {"type": "string"}}},
]

# Combined schemas
COMBINED_SCHEMAS = [
    {"anyOf": [{"type": "string"}, {"type": "integer"}]},
    {"oneOf": [{"type": "number", "multipleOf": 5}, {"type": "number", "multipleOf": 3}]},
    {"allOf": [{"type": "string"}, {"minLength": 5}]},
]

COMPLEX_NESTED_SCHEMAS = [
    {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "age": {"type": "integer", "minimum": 18},
                    "emails": {"type": "array", "items": {"type": "string", "format": "email"}},
                },
                "required": ["name", "age"],
            }
        },
    },
    {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "tags": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
            },
            "required": ["id"],
        },
        "minItems": 1,
        "maxItems": 10,
    },
]

SCHEMAS_BY_FAMILY = {
    "basic_types": BASIC_TYPES,
    "strings": STRING_CONSTRAINTS + PATTERN_WITH_LENGTH_CONSTRAINTS,
    "numbers": NUMBER_CONSTRAINTS,
    "arrays_and_objects": ARRAY_CONSTRAINTS + OBJECT_CONSTRAINTS,
    "nested_and_combined": COMBINED_SCHEMAS + COMPLEX_NESTED_SCHEMAS,
}


def _generate(contexts, schemas):
    # Drop what a previous iteration memoized, so each one pays for a cold run.
    clear_all()
    for context in contexts:
        for schema in schemas:
            for _ in cover_schema_iter(context, schema):
                pass


@pytest.mark.benchmark(group="coverage-values")
@pytest.mark.parametrize("schemas", SCHEMAS_BY_FAMILY.values(), ids=SCHEMAS_BY_FAMILY)
def test_coverage_values(benchmark, schemas):
    benchmark(_generate, CONTEXTS, schemas)


@pytest.mark.benchmark(group="coverage-values")
def test_coverage_values_for_formats(benchmark):
    benchmark(_generate, [FORMAT_CONTEXT], FORMAT_WITH_LENGTH_CONSTRAINTS)
