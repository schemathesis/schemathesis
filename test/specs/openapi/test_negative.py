import json
import math
import re
import uuid
from urllib.parse import parse_qs, unquote, urlparse

import jsonschema_rs
import pytest
import requests
from _pytest.main import ExitCode
from flask import jsonify, request
from hypothesis import HealthCheck, Phase, assume, given, settings
from hypothesis import strategies as st
from hypothesis.errors import NoSuchExample
from jsonschema_rs import canonical

import schemathesis
from schemathesis.config import GenerationConfig
from schemathesis.core import string_to_boolean
from schemathesis.core.control import SkipTest
from schemathesis.core.deserialization import parse_json_sequence
from schemathesis.core.jsonschema import CANONICALIZE_DRAFT_BY_VALIDATOR, _is_valid_uuid, make_validator
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY
from schemathesis.core.mutations import Mutation, MutationChannel, OperatorKind
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import deepclone
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.jsonschema.builder import build
from schemathesis.generation.meta import TestPhase
from schemathesis.generation.value import GeneratedValue
from schemathesis.openapi.generation.filters import is_valid_header
from schemathesis.specs.openapi._hypothesis import get_default_format_strategies
from schemathesis.specs.openapi.negative import (
    _with_syntax_fuzzing,
    is_non_empty_query,
    mutated_schemas,
    negative_strategy,
)
from schemathesis.specs.openapi.negative.mutations import (
    MutationContext,
    MutationTargetDescriptor,
    WalkStep,
    change_type,
    compute_mutation_targets,
    negate_constraints,
    prevent_unsatisfiable_schema,
    remove_required_property,
)
from schemathesis.specs.openapi.negative.utils import can_negate
from schemathesis.transport.requests import REQUESTS_TRANSPORT
from test.utils import assert_requests_call, bounding_box_operation, find_first, iter_strings, run_given

MAX_EXAMPLES = 15
SUPPRESSED_HEALTH_CHECKS = [HealthCheck.too_slow, HealthCheck.filter_too_much, HealthCheck.data_too_large]
OBJECT_SCHEMA = {
    "type": "object",
    "properties": {
        "foo": {"type": "string"},
        "bar": {"type": "integer"},
        "baf": {"type": ["integer"]},
        "baz": {"type": ["array", "object"]},
        "bad": {},
    },
    "required": [
        "foo",
        "bar",
        "baf",
        "baz",
    ],
}
ARRAY_SCHEMA = {"type": "array", "items": OBJECT_SCHEMA}
EMPTY_OBJECT_SCHEMA = {
    "type": "object",
}
INTEGER_SCHEMA = {
    "type": "integer",
}


def validate_schema(schema):
    """Draft4Validator construction raises on an invalid schema."""
    jsonschema_rs.Draft4Validator(schema)


def from_schema(schema):
    return build(schema, draft=CANONICALIZE_DRAFT_BY_VALIDATOR[jsonschema_rs.Draft4Validator], formats={})


def accepts_a_value(schema):
    return (
        jsonschema_rs.canonicalize(
            schema, draft=CANONICALIZE_DRAFT_BY_VALIDATOR[jsonschema_rs.Draft4Validator]
        ).satisfiability()
        is not canonical.Satisfiability.NO
    )


@pytest.mark.parametrize(
    ("location", "schema"),
    [(location, OBJECT_SCHEMA) for location in sorted(set(ParameterLocation) - {ParameterLocation.UNKNOWN})]
    + [
        # These schemas are only possible for "body"
        (ParameterLocation.BODY, EMPTY_OBJECT_SCHEMA),
        (ParameterLocation.BODY, ARRAY_SCHEMA),
        (ParameterLocation.BODY, INTEGER_SCHEMA),
    ],
)
@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_top_level_strategy(data, location, schema):
    if location != ParameterLocation.BODY and schema.get("type") == "object":
        # It always comes this way from Schemathesis
        schema["additionalProperties"] = False
    validate_schema(schema)
    validator = jsonschema_rs.Draft4Validator(schema)
    result = data.draw(
        negative_strategy(
            schema,
            operation_label="GET /users/",
            location=location,
            media_type="application/json",
            custom_formats=get_default_format_strategies(),
            generation_config=GenerationConfig(),
            validator_cls=jsonschema_rs.Draft4Validator,
        )
    )
    assert isinstance(result, GeneratedValue)
    instance = result.value
    # bytes are never valid JSON, so they're always invalid
    if not isinstance(instance, bytes):
        assert not validator.is_valid(instance)
    if location.is_in_header:
        assert is_valid_header(instance)


@pytest.mark.parametrize(
    ("mutation", "schema", "location", "validate"),
    [
        # No constraints besides `type`
        (negate_constraints, {"type": "integer"}, ParameterLocation.BODY, True),
        # Missing type (i.e. all types are possible)
        (change_type, {}, ParameterLocation.BODY, True),
        # All types explicitly
        (
            change_type,
            {"type": ["string", "integer", "number", "object", "array", "boolean", "null"]},
            ParameterLocation.BODY,
            True,
        ),
        # No properties to remove
        (remove_required_property, {}, ParameterLocation.BODY, True),
        # Non-"object" type
        (remove_required_property, {"type": "array"}, ParameterLocation.BODY, True),
        # Query and path parameters are always strings
        (change_type, {"type": "string"}, ParameterLocation.PATH, True),
        (change_type, {"type": "string"}, ParameterLocation.QUERY, True),
        # Binary strings accept any bytes
        (change_type, {"type": "string", "format": "binary"}, ParameterLocation.BODY, True),
        # Every value can be written as a string
        (negate_constraints, {"anyOf": [{}, {"type": "integer"}]}, ParameterLocation.BODY, True),
    ],
)
@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_failing_mutations(data, mutation, schema, location, validate):
    if validate:
        validate_schema(schema)
    original_schema = deepclone(schema)
    result = mutation(
        MutationContext(
            keywords=schema,
            non_keywords={},
            location=location,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=(),
        ),
        data.draw,
        schema,
    )
    assert result is None
    assert schema == original_schema


@pytest.mark.parametrize(
    ("media_type", "schema"),
    [("application/x-www-form-urlencoded", {"type": "string"}), ("application/xml", {"type": "string"})],
    ids=["urlencoded", "xml"],
)
@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_change_type_non_json_media_types(data, media_type, schema):
    schema = deepclone(schema)
    original_schema = deepclone(schema)
    context = MutationContext(
        keywords=schema,
        non_keywords={},
        location=ParameterLocation.BODY,
        media_type=media_type,
        allow_extra_parameters=True,
        target_descriptors=(),
    )
    result = change_type(context, data.draw, schema)
    assert result is None
    assert schema == original_schema


@pytest.mark.parametrize(
    ("mutation", "schema"),
    [
        (negate_constraints, {"type": "integer", "minimum": 42}),
        (negate_constraints, {"minimum": 42}),
        (change_type, {"type": "object"}),
        (change_type, {"type": ["object", "array"]}),
        (change_type, {"type": ["string", "integer", "number", "object", "array", "boolean"]}),
        (remove_required_property, {"properties": {"foo": {}}, "required": ["foo"]}),
        (remove_required_property, {"properties": {"foo": {}, "bar": {}}, "required": ["foo"]}),
        (remove_required_property, {"required": ["foo"]}),
    ],
)
@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_successful_mutations(data, mutation, schema):
    validate_schema(schema)
    validator = jsonschema_rs.Draft4Validator(schema)
    schema = deepclone(schema)
    result = mutation(
        MutationContext(
            keywords=schema,
            non_keywords={},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=(),
        ),
        data.draw,
        schema,
    )
    assert result is not None
    validate_schema(schema)
    new_instance = data.draw(from_schema(schema))
    # An undeclared key can repeat the removed property name; negative generation filters such values out.
    if mutation is remove_required_property and isinstance(new_instance, dict):
        assume(result.parameter not in new_instance)
    assert not validator.is_valid(new_instance)


@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "properties": {
                "foo": {"type": "integer"},
            },
            "required": [
                "foo",
            ],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "foo": {"type": "string", "minLength": 5},
            },
            "required": [
                "foo",
            ],
            "additionalProperties": False,
        },
    ],
)
@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_path_parameters_are_string(data, schema):
    validator = jsonschema_rs.Draft4Validator(schema)
    new_schema = deepclone(schema)
    new_schema, _ = data.draw(
        mutated_schemas(
            keywords=new_schema,
            non_keywords={},
            location=ParameterLocation.PATH,
            media_type=None,
            allow_extra_parameters=True,
            target_descriptors=compute_mutation_targets(new_schema),
        )
    )
    assert new_schema["type"] == "object"
    validate_schema(new_schema)
    new_instance = data.draw(from_schema(new_schema))
    assert not isinstance(new_instance["foo"], ((list, dict)))
    assert len(new_instance) == 1
    assert not validator.is_valid(new_instance)


@pytest.mark.parametrize("key", ["components", "description"])
@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_custom_fields_are_intact(data, key):
    # Non-JSON Schema keys such as Open API `components` must stay intact.
    schema = {
        "type": "object",
        "properties": {"X-Foo": {"type": "string", "maxLength": 5}},
        "additionalProperties": False,
    }
    new_schema, _ = data.draw(
        mutated_schemas(
            keywords=schema,
            non_keywords={key: {}},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=compute_mutation_targets(schema),
        )
    )
    assert key in new_schema


def _assert_drawn_values_invalid(data, mutated_schema, original_schema):
    value = data.draw(
        build(
            mutated_schema,
            draft=CANONICALIZE_DRAFT_BY_VALIDATOR[jsonschema_rs.Draft202012Validator],
            formats=get_default_format_strategies(),
        )
    )
    assert not jsonschema_rs.Draft202012Validator(original_schema).is_valid(value), (
        f"Valid against the original: {value!r}"
    )


def _without_pattern_exclusion(schema):
    # Which strings a wire-level exclusion bars is checked end to end, not by its regex text.
    return {key: value for key, value in schema.items() if not (key == "not" and set(value) == {"pattern"})}


NOT_ZERO_OR_ONE = {"not": {"enum": [0, 1]}}
NOT_WHOLE = {"not": {"multipleOf": 1}}
PLAIN_TYPES = {name: {"type": name} for name in ("string", "integer", "number", "object", "array", "boolean", "null")}


@pytest.mark.parametrize(
    ("location", "schema", "original_value", "expected_by_type"),
    [
        (
            ParameterLocation.QUERY,
            {"type": ["boolean", "number", "null", "object", "array"], "maxLength": 5, "minimum": 1},
            "array | boolean | null | number | object",
            {"string": {"type": "string", "maxLength": 5}},
        ),
        (
            ParameterLocation.BODY,
            {"type": ["integer", "string", "object", "array", "boolean", "null"], "minimum": 1},
            "array | boolean | integer | null | object | string",
            {"number": {"type": "number", **NOT_WHOLE}},
        ),
        (
            ParameterLocation.PATH,
            {"type": ["integer", "number"], "minimum": 1},
            "integer | number",
            {"string": PLAIN_TYPES["string"], "null": PLAIN_TYPES["null"], "boolean": PLAIN_TYPES["boolean"]},
        ),
        (
            ParameterLocation.BODY,
            {"type": "integer", "minimum": 1},
            "integer",
            {
                **{name: PLAIN_TYPES[name] for name in PLAIN_TYPES if name != "integer"},
                "number": {"type": "number", **NOT_WHOLE},
            },
        ),
        (
            ParameterLocation.QUERY,
            {"type": "integer"},
            "integer",
            {
                **{name: PLAIN_TYPES[name] for name in PLAIN_TYPES if name != "integer"},
                "number": {"type": "number", **NOT_WHOLE},
                "array": {"type": "array", "minItems": 2, "items": {"not": {"enum": [None, [], {}]}}},
            },
        ),
        (
            ParameterLocation.QUERY,
            {"type": "boolean"},
            "boolean",
            {
                "string": PLAIN_TYPES["string"],
                "integer": {"type": "integer", **NOT_ZERO_OR_ONE},
                "number": {"type": "number", **NOT_ZERO_OR_ONE},
                "null": PLAIN_TYPES["null"],
            },
        ),
        (
            ParameterLocation.PATH,
            {"type": "boolean"},
            "boolean",
            {
                "string": PLAIN_TYPES["string"],
                "integer": {"type": "integer", **NOT_ZERO_OR_ONE},
                "number": {"type": "number", **NOT_ZERO_OR_ONE},
                "null": PLAIN_TYPES["null"],
            },
        ),
        (
            ParameterLocation.HEADER,
            {"type": "boolean"},
            "boolean",
            {name: PLAIN_TYPES[name] for name in PLAIN_TYPES if name != "boolean"},
        ),
        (
            ParameterLocation.BODY,
            {"type": "boolean"},
            "boolean",
            {name: PLAIN_TYPES[name] for name in PLAIN_TYPES if name != "boolean"},
        ),
    ],
    ids=[
        "query-single-candidate",
        "body-single-candidate",
        "path-numeric",
        "body-integer",
        "query-integer",
        "query-boolean",
        "path-boolean",
        "header-boolean",
        "body-boolean",
    ],
)
def test_change_type_result(location, schema, original_value, expected_by_type):
    def change(data):
        mutated_schema = deepclone(schema)
        mutation = change_type(_mutation_context(location), data.draw, mutated_schema)
        return mutation, mutated_schema

    @run_given(st.data(), max_examples=10)
    def check(data):
        mutation, mutated_schema = change(data)
        new_type = mutated_schema["type"]
        assert (_without_pattern_exclusion(mutated_schema), mutation) == (
            expected_by_type[new_type],
            Mutation(
                path=(),
                parameter_location=location,
                schema_pointer="",
                channel=MutationChannel.SCHEMA,
                operator=OperatorKind.CHANGE_TYPE,
                keywords=("type",),
                parameter=None,
                original_value=original_value,
                new_value=new_type,
            ),
        )
        _assert_drawn_values_invalid(data, mutated_schema, schema)

    for new_type in expected_by_type:
        find_first(
            st.data(),
            lambda data, new_type=new_type: change(data)[1]["type"] == new_type,
            # Path parameters turn into null or boolean in about one case in twenty.
            max_examples=500,
        )


@pytest.mark.parametrize(
    ("location", "schema", "expected_schema", "parameter", "original_value"),
    [
        (
            ParameterLocation.QUERY,
            {"type": "object", "properties": {"a": {}}, "required": ["a"]},
            {"type": "object", "properties": {"a": {}}, "not": {"required": ["a"]}},
            "a",
            ["a"],
        ),
        (
            ParameterLocation.QUERY,
            {"type": "object", "properties": {"a": {}, "b": {}}, "required": ["a", "b"]},
            {"type": "object", "properties": {"a": {}, "b": {}}, "not": {"required": ["a", "b"]}},
            None,
            ["a", "b"],
        ),
        (
            ParameterLocation.PATH,
            {"type": "string", "minLength": 1, "maxLength": 5},
            {"type": "string", "minLength": 1, "not": {"maxLength": 5}},
            None,
            None,
        ),
        (
            ParameterLocation.BODY,
            {"type": "string", "maxLength": 5, BUNDLE_STORAGE_KEY: {"A": {"type": "integer"}}},
            {"type": "string", "not": {"maxLength": 5}, BUNDLE_STORAGE_KEY: {"A": {"type": "integer"}}},
            None,
            None,
        ),
    ],
    ids=["single-required", "many-required", "path-min-length-one", "bundled"],
)
def test_negate_constraints_result(location, schema, expected_schema, parameter, original_value):
    keywords = tuple(key for key in expected_schema["not"])

    @run_given(st.data(), max_examples=10)
    def check(data):
        mutated_schema = deepclone(schema)
        mutation = negate_constraints(_mutation_context(location), data.draw, mutated_schema)
        _assert_drawn_values_invalid(data, mutated_schema, schema)
        assert (mutated_schema, mutation) == (
            expected_schema,
            Mutation(
                path=(),
                parameter_location=location,
                schema_pointer="",
                channel=MutationChannel.SCHEMA,
                operator=OperatorKind.NEGATE_CONSTRAINTS,
                keywords=keywords,
                parameter=parameter,
                original_value=original_value,
                new_value=None,
            ),
        )


def _negated_keywords(schema, data):
    mutation = negate_constraints(_mutation_context(ParameterLocation.BODY), data.draw, deepclone(schema))
    return mutation.keywords


def test_negate_constraints_never_negates_exclusive_bound_without_its_bound():
    with pytest.raises(NoSuchExample):
        find_first(
            st.data(),
            lambda data: _negated_keywords({"minimum": 5, "exclusiveMinimum": True}, data) == ("exclusiveMinimum",),
            # Proving absence needs more draws than the default budget.
            max_examples=100,
        )


ROOT_TARGET_ONLY = (MutationTargetDescriptor(walk=()),)


@pytest.mark.parametrize(
    ("location", "keywords", "expected"),
    [
        (
            ParameterLocation.HEADER,
            {
                "type": "object",
                "properties": {"X-C": False, "X-B": True, "X-A": {"type": "string", "maxLength": 3}},
                "additionalProperties": False,
                "required": ["X-A"],
            },
            {
                "type": "object",
                "properties": {
                    "X-C": False,
                    "X-B": {"type": "string", "format": "_header_value"},
                    "X-A": {"type": "string", "maxLength": 3, "format": "_header_value"},
                },
                "additionalProperties": False,
                "not": {"required": ["X-A"]},
            },
        ),
        (
            ParameterLocation.QUERY,
            {"type": "object", "properties": {"a": {"type": "string"}}, "minProperties": 2},
            {"type": "object", "properties": {"a": {"type": "string"}}, "not": {"minProperties": 2}},
        ),
        (
            ParameterLocation.QUERY,
            {"type": "object", "properties": {"a": {"type": "string"}}, "maxProperties": 2},
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "not": {"maxProperties": 2},
                "minProperties": 1,
            },
        ),
    ],
    ids=["header", "negated-min-properties", "non-empty-object"],
)
def test_mutated_parameter_container_schema(location, keywords, expected):
    @run_given(
        mutated_schemas(
            keywords=keywords,
            non_keywords={BUNDLE_STORAGE_KEY: {}, "x-extra": 1},
            location=location,
            media_type=None,
            allow_extra_parameters=False,
            target_descriptors=ROOT_TARGET_ONLY,
        ),
        st.data(),
        max_examples=10,
    )
    def check(value, data):
        new_schema, _ = value
        assert new_schema == {**expected, BUNDLE_STORAGE_KEY: {}, "x-extra": 1}
        _assert_drawn_values_invalid(data, new_schema, keywords)


def test_mutated_headers_occasionally_allow_undeclared_names():
    keywords = {
        "type": "object",
        "properties": {"X-A": {"type": "string", "maxLength": 3}},
        "additionalProperties": False,
    }
    new_schema, _ = find_first(
        mutated_schemas(
            keywords=keywords,
            non_keywords={},
            location=ParameterLocation.HEADER,
            media_type=None,
            allow_extra_parameters=True,
            target_descriptors=ROOT_TARGET_ONLY + (MutationTargetDescriptor(walk=(WalkStep("properties", "X-A"),)),),
        ),
        lambda value: value[0]["additionalProperties"] is not False,
        max_examples=100,
    )
    assert new_schema["additionalProperties"] == {"type": "string", "format": "_header_value"}


def test_mutated_secondary_target_is_drawn_from_the_whole_pool():
    keywords = {
        "type": "object",
        "properties": {name: {"type": "string", "maxLength": 3} for name in ("a", "b", "c")},
    }
    find_first(
        mutated_schemas(
            keywords=keywords,
            non_keywords={},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=compute_mutation_targets(keywords),
        ),
        lambda value: {mutation.parameter for mutation in value[1].mutations} == {"b", "c"},
        # Two specific targets in one case is rare, so a single match needs a wider search.
        max_examples=500,
    )


# Error feedback may reshape the schema after its targets are recorded.
def test_mutated_skips_targets_missing_from_the_schema():
    keywords = {"type": "object", "properties": {"a": {"type": "string", "maxLength": 3}}}

    @run_given(
        mutated_schemas(
            keywords=keywords,
            non_keywords={},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=tuple(
                MutationTargetDescriptor(walk=(WalkStep("properties", name),)) for name in ("a", "removed")
            ),
        ),
        st.data(),
        max_examples=10,
        derandomize=True,
    )
    def check(value, data):
        new_schema, metadata = value
        assert [mutation.parameter for mutation in metadata.mutations] == ["a"]
        assert new_schema["required"] == ["a"]
        _assert_drawn_values_invalid(data, new_schema, keywords)


def test_mutated_property_target_keeps_object_non_empty():
    keywords = {"type": "object", "properties": {"a": {"type": "string", "maxLength": 3}}}

    @run_given(
        mutated_schemas(
            keywords=keywords,
            non_keywords={},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=(MutationTargetDescriptor(walk=(WalkStep("properties", "a"),)),),
        ),
        st.data(),
        max_examples=10,
    )
    def check(value, data):
        new_schema, _ = value
        assert {key: value for key, value in new_schema.items() if key != "properties"} == {
            "type": "object",
            "required": ["a"],
            "minProperties": 1,
        }
        _assert_drawn_values_invalid(data, new_schema, keywords)


@pytest.mark.parametrize(
    "schema, validator_cls",
    [
        ({"minimum": 5, "exclusiveMinimum": True}, jsonschema_rs.Draft4Validator),
        ({"maximum": 5, "exclusiveMaximum": True}, jsonschema_rs.Draft4Validator),
        (
            {"maximum": 5, "exclusiveMaximum": True, "minimum": 1, "exclusiveMinimum": True},
            jsonschema_rs.Draft4Validator,
        ),
        (
            {"type": "integer", "maximum": 365.0, "exclusiveMinimum": 0.0, "title": "Nights"},
            jsonschema_rs.Draft202012Validator,
        ),
    ],
)
@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_negate_constraints_keep_dependencies(data, schema, validator_cls):
    schema = deepclone(schema)
    negate_constraints(
        MutationContext(
            keywords=schema,
            non_keywords={},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=(),
        ),
        data.draw,
        schema,
    )
    # Building a validator checks the schema; `exclusiveMaximum`/`exclusiveMinimum` need their `maximum`/`minimum`.
    validator_cls(schema)


@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_no_unsatisfiable_schemas(data):
    schema = {"type": "object", "required": ["foo"]}
    mutated_schema, _ = data.draw(
        mutated_schemas(
            keywords=schema,
            non_keywords={},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=compute_mutation_targets(schema),
        )
    )
    assert accepts_a_value(mutated_schema)


@given(data=st.data())
# The crashing mutation is rare, so the sweep needs many draws.
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=100, derandomize=True)
def test_mutated_body_with_shared_ref_does_not_crash(data):
    schema = {
        "type": "object",
        "required": ["entries"],
        "properties": {
            "entries": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["id"],
                    "properties": {
                        "id": {"type": "string", "minLength": 1, "maxLength": 80},
                        "key": {"$ref": "#/x-bundled/ProduceData"},
                        "value": {"$ref": "#/x-bundled/ProduceData"},
                    },
                },
            }
        },
        BUNDLE_STORAGE_KEY: {
            "ProduceData": {
                "type": "object",
                "properties": {
                    "data": {
                        "anyOf": [
                            {"type": "string", "minLength": 1},
                            {"type": "object", "minProperties": 1},
                        ]
                    },
                    "type": {"type": "string", "minLength": 1},
                },
            }
        },
    }
    data.draw(
        mutated_schemas(
            keywords=schema,
            non_keywords={},
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=compute_mutation_targets(schema),
        )
    )


@given(data=st.data())
# The crashing mutation is rare, so the sweep needs many draws.
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=100, derandomize=True)
def test_mutated_body_with_bundled_ref_and_inline_enum_does_not_crash(data):
    keywords = {
        "type": "object",
        "required": ["operation"],
        "properties": {
            "operation": {
                "$ref": "#/x-bundled/AclOperation",
                "enum": ["ALL", "READ", "WRITE", "CREATE", "DELETE", "ALTER", "DESCRIBE"],
            },
            "permission": {
                "$ref": "#/x-bundled/AclPermission",
                "enum": ["ALLOW", "DENY"],
            },
        },
    }
    non_keywords = {
        BUNDLE_STORAGE_KEY: {
            "AclOperation": {"type": "string"},
            "AclPermission": {"type": "string"},
        }
    }
    data.draw(
        mutated_schemas(
            keywords=keywords,
            non_keywords=non_keywords,
            location=ParameterLocation.BODY,
            media_type="application/json",
            allow_extra_parameters=True,
            target_descriptors=compute_mutation_targets({**keywords, **non_keywords}),
        )
    )


@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=50, derandomize=True)
def test_mutated_query_with_anyof_null_bundled_ref_and_inline_enum_does_not_crash(data):
    # FastAPI's `Optional[Enum]` query param shape: `anyOf:[{$ref}, {type:null}]` with a sibling enum.
    keywords = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "category": {
                "anyOf": [{"$ref": "#/x-bundled/Category"}, {"type": "null"}],
                "enum": ["frontend", "backend", "devops", "docs-as-code"],
            },
        },
    }
    non_keywords = {
        BUNDLE_STORAGE_KEY: {
            "Category": {
                "type": "string",
                "enum": ["frontend", "backend", "devops", "docs-as-code"],
            },
        }
    }
    data.draw(
        mutated_schemas(
            keywords=keywords,
            non_keywords=non_keywords,
            location=ParameterLocation.QUERY,
            media_type=None,
            allow_extra_parameters=False,
            target_descriptors=compute_mutation_targets({**keywords, **non_keywords}),
        )
    )


def test_openapi_31_legacy_exclusive_bounds_in_response_schema(ctx):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "type": "integer",
                        "minimum": 1,
                        "exclusiveMinimum": True,
                    }
                )
            },
        },
        version="3.1.0",
    )
    response_def = operation.responses.get("200")
    assert response_def is not None
    resolved = response_def.get_schema("application/json")
    # Draft 2020-12 ignores a boolean `exclusiveMinimum`, so the bound must be upgraded to a number.
    assert resolved.schema == {"type": "integer", "exclusiveMinimum": 1}


def test_openapi_31_legacy_exclusive_bounds_in_negative_generation(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "number", "minimum": 0, "exclusiveMinimum": True}),
        },
        version="3.1.0",
    )

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=1)
    def test(case):
        pass


def test_openapi_31_prefix_items_query_param_negative_generation(ctx):
    # Draft 2020-12 `prefixItems` must not fail meta-validation in the negative-path validator.
    operation = bounding_box_operation(ctx)

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=1)
    def test(case):
        pass


def test_openapi_31_prefix_items_body_negative_generation(ctx):
    operation = ctx.openapi.load_operation(
        "POST /box",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "box": {
                            "type": "array",
                            "prefixItems": [{"type": "integer"}],
                            "items": False,
                        }
                    },
                },
                required=None,
            ),
        },
        version="3.1.0",
    )

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=1)
    def test(case):
        pass


def test_negative_json_sequence_body_reads_as_an_invalid_stream(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": {"application/jsonl": {"itemSchema": {"type": "integer"}}}},
        },
        version="3.2.0",
    )
    validator = jsonschema_rs.validator_for({"type": "array", "items": {"type": "integer"}})

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10, derandomize=True)
    def test(case):
        records = parse_json_sequence(REQUESTS_TRANSPORT.serialize_case(case)["data"], case.media_type)
        assert not validator.is_valid(records), f"Reads as a valid stream: {case.body!r}"


@pytest.mark.parametrize(
    ("definition", "required"),
    [
        ({"type": "object", "properties": {"b": {"type": "integer"}}}, ["a"]),
        ({"type": "array", "items": {"type": "integer"}, "xml": {"wrapped": True}}, ["a"]),
        ({"enum": ["x", ""]}, ["a"]),
        ({"$ref": "#/components/schemas/Empty"}, ["a"]),
        ({"type": "integer", "xml": {"attribute": True}}, []),
        ({"type": "integer", "xml": {"nodeType": "text"}}, []),
    ],
    ids=[
        "object",
        "wrapped-array",
        "enum-with-empty-string",
        "referenced-object",
        "optional-attribute",
        "optional-text",
    ],
)
def test_xml_null_is_not_negative_if_its_empty_form_is_valid(ctx, definition, required):
    # Servers ignoring `xsi:nil` read a null as an empty element.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"a": definition}, "required": required},
                media_type="application/xml",
            )
        },
        components={"schemas": {"Empty": {"allOf": [{"type": "object"}, {"properties": {"b": {"type": "integer"}}}]}}},
        version="3.2.0",
    )

    # A null takes the place of a whole object in about 1 of 100 cases.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=400, derandomize=True)
    def test(case):
        assert not isinstance(case.body, dict) or case.body.get("a", "") is not None, f"Reads as valid: {case.body!r}"


@pytest.mark.parametrize(
    ("version", "media_type_object", "expected"),
    [
        ("3.2.0", {"itemSchema": {}}, False),
        ("3.2.0", {"itemSchema": True}, False),
        ("3.2.0", {"itemSchema": {"type": "integer"}}, True),
        ("3.1.0", {"schema": {"type": "object"}}, True),
        ("3.1.0", {"schema": {"required": ["id"]}}, True),
    ],
    ids=["any-item", "true-item", "integer-item", "single-record-object", "single-record-untyped-object"],
)
def test_json_sequence_body_is_negatable_only_with_violations_on_the_wire(ctx, version, media_type_object, expected):
    # A non-array value goes out as one record, so with every item allowed any body reads as a valid stream.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": {"application/jsonl": media_type_object}},
        },
        version=version,
    )
    assert [body.is_negatable for body in operation.body] == [expected]


@pytest.mark.parametrize(
    "media_type", ["application/x-www-form-urlencoded", "application/xml"], ids=["urlencoded", "xml"]
)
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string"}, False),
        ({"type": ["string", "null"]}, False),
        ({"type": ["integer", "string"]}, False),
        ({"$ref": "#/components/schemas/Text"}, False),
        ({"type": "string", "minLength": 1}, True),
        ({"$ref": "#/components/schemas/Code"}, True),
        ({"type": "string", "format": "objectid"}, False),
        ({"type": "string", "pattern": ".*"}, False),
        ({"type": "object", "required": ["id"]}, True),
        ({"properties": {"id": {"type": "integer"}}, "required": ["id"]}, True),
    ],
    ids=[
        "string",
        "nullable-string",
        "string-or-integer",
        "referenced-string",
        "min-length",
        "referenced-min-length",
        "unknown-format",
        "pattern-of-any-text",
        "object",
        "untyped-object",
    ],
)
def test_text_body_is_negatable_only_by_its_constraints(ctx, media_type, schema, expected):
    # These bodies are text on the wire, so they always match a schema that only asks for a string.
    operation = ctx.openapi.load_operation(
        "POST /token",
        {"requestBody": ctx.openapi.request_body(schema, media_type=media_type)},
        components={"schemas": {"Text": {"type": "string"}, "Code": {"type": "string", "minLength": 1}}},
        version="3.1.0",
    )
    assert [body.is_negatable for body in operation.body] == [expected]


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object"},
        {"type": "object", "properties": {"name": {"type": "string"}, "id": {"type": "string", "format": "objectid"}}},
        {"type": "object", "additionalProperties": {"type": "string"}},
    ],
    ids=["any-fields", "optional-strings", "map-of-strings"],
)
def test_form_accepting_any_fields_leaves_nothing_to_negate(ctx, schema):
    operation = ctx.openapi.load_operation(
        "POST /contact",
        {"requestBody": ctx.openapi.request_body(schema, media_type="application/x-www-form-urlencoded")},
    )
    operation.schema.config.generation.update(modes=[GenerationMode.NEGATIVE])

    with pytest.raises(SkipTest, match="Impossible to generate negative test cases"):

        @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=1)
        def test(case):
            pass


def _is_integer(text):
    return re.fullmatch("-?[0-9]+", text) is not None


def _negative_form_texts(ctx, schema, encoding=None):
    operation = ctx.openapi.load_operation(
        "POST /orders",
        {
            "requestBody": {
                "required": True,
                "content": {"application/x-www-form-urlencoded": {"schema": schema, "encoding": encoding or {}}},
            }
        },
    )
    sent = []

    @given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE))
    @settings(max_examples=30, database=None, deadline=None, derandomize=True)
    def test(case):
        request = requests.Request(**case.as_transport_kwargs(base_url="http://127.0.0.1")).prepare()
        sent.append(parse_qs(request.body, keep_blank_values=True))

    test()
    return sent


@pytest.mark.parametrize("is_split", [False, True], ids=["form", "all-of"])
@pytest.mark.parametrize(
    ("field", "encoding", "is_valid"),
    [
        ({"type": "integer"}, {}, lambda texts: any(_is_integer(text) for text in texts)),
        ({"type": "boolean"}, {}, lambda texts: any(text in ("true", "false", "0", "1") for text in texts)),
        ({"type": "array", "items": {"type": "integer"}}, {}, lambda texts: all(_is_integer(text) for text in texts)),
        (
            {"type": "array", "items": {"type": "integer"}},
            {"explode": False},
            lambda texts: all(_is_integer(item) for text in texts for item in text.split(",")),
        ),
    ],
    ids=["integer", "boolean", "array", "joined-array"],
)
def test_form_fields_are_sent_with_wrong_types(ctx, field, encoding, is_valid, is_split):
    fields = {**{f"note{number}": {"type": "string"} for number in range(24)}, "field": field}
    form = {"type": "object", "properties": fields}
    if is_split:
        form = {"allOf": [{"type": "object", "properties": {name: schema}} for name, schema in fields.items()]}
    for sent in _negative_form_texts(ctx, form, {"field": encoding}):
        assert "field" in sent and not is_valid(sent["field"]), sent


def test_form_without_required_object_is_negative_only_if_nothing_reads_as_its_members(ctx):
    form = {
        "type": "object",
        "properties": {"attributes": {"type": "object"}, "ttl": {"type": "integer", "maximum": 100}},
        "required": ["attributes"],
    }
    for sent in _negative_form_texts(ctx, form):
        ttl = sent.get("ttl", [])
        has_valid_ttl = not ttl or any(_is_integer(text) and int(text) <= 100 for text in ttl)
        assert not (has_valid_ttl and sent.keys() - {"ttl", "attributes"}), sent


@pytest.mark.hypothesis_nested
def test_optional_query_param_negation(ctx):
    operation = ctx.openapi.load_operation(
        "GET /bug",
        {
            "parameters": [
                ctx.openapi.parameter("query", "key1", {"type": "string"}, required=False),
            ]
        },
    )

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10)
    def test(case):
        request = requests.PreparedRequest()
        request.prepare(**case.as_transport_kwargs(base_url="http://127.0.0.1"))
        assert urlparse(request.url).query != ""


@pytest.mark.parametrize(
    "parameter_schema",
    [{"type": "boolean"}, {"type": "string", "enum": ["asc"]}, {"type": "string", "minLength": 1}],
    ids=["boolean", "enum", "min-length"],
)
def test_allow_empty_value_is_not_generated_as_negative(ctx, parameter_schema):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "get": {
                    "parameters": [
                        {
                            "name": "filter",
                            "in": "query",
                            "required": True,
                            "allowEmptyValue": True,
                            "schema": parameter_schema,
                        }
                    ],
                }
            }
        }
    )

    with pytest.raises(NoSuchExample):
        find_first(
            schema["/items"]["GET"].as_strategy(generation_mode=GenerationMode.NEGATIVE),
            lambda case: case.query == {"filter": ""},
            # The excluded value is rare, so a small budget would pass without looking.
            max_examples=100,
        )


def _wire_readings(value):
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif value is None:
        text = "null"
    else:
        text = str(value)
    readings = [text]
    if text.lower() == "null":
        readings.append(None)
    boolean = string_to_boolean(text)
    if isinstance(boolean, bool):
        readings.append(boolean)
    if re.fullmatch(r"-?\d+", text):
        readings.append(int(text))
    if re.fullmatch(r"-?\d+(\.\d*)?([eE][+-]?\d+)?", text):
        readings.append(float(text))
    return readings


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("version", "location", "parameter_schema", "allow_empty_value"),
    [
        ("3.0.2", ParameterLocation.QUERY, {"type": "boolean", "nullable": True}, True),
        ("3.0.2", ParameterLocation.QUERY, {"type": "boolean"}, True),
        ("3.1.0", ParameterLocation.QUERY, {"type": ["boolean", "null"]}, True),
        ("3.0.2", ParameterLocation.QUERY, {"type": "boolean", "nullable": True}, False),
        ("3.0.2", ParameterLocation.QUERY, {"type": "integer"}, False),
        ("3.0.2", ParameterLocation.QUERY, {"type": "number"}, False),
        ("3.0.2", ParameterLocation.PATH, {"type": "integer"}, False),
        ("3.0.2", ParameterLocation.PATH, {"type": "number"}, False),
        ("3.0.2", ParameterLocation.PATH, {"type": "boolean"}, False),
        ("3.1.0", ParameterLocation.QUERY, {"type": ["integer", "string"], "maximum": 3}, False),
    ],
    ids=[
        "nullable-empty",
        "empty",
        "type-array-empty",
        "nullable",
        "query-integer",
        "query-number",
        "path-integer",
        "path-number",
        "path-boolean",
        "query-type-array",
    ],
)
def test_negative_parameter_value_is_invalid_as_sent(ctx, version, location, parameter_schema, allow_empty_value):
    # A string whose text is a value a sibling branch accepts is that value once it reaches the server.
    parameter = ctx.openapi.parameter(location.value, "value", parameter_schema)
    if allow_empty_value:
        parameter["allowEmptyValue"] = True
    path = "/items/{value}" if location == ParameterLocation.PATH else "/items"
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]}, version=version)
    validator = make_validator(
        operation.get_parameter_set(location).items[0].validation_schema,
        operation.schema.adapter.jsonschema_validator_cls,
    )

    # Strings whose text is an accepted value are a small slice of the negative space.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100, derandomize=True)
    def test(case):
        container = case.get_container(location) or {}
        mutations = case.meta.phase.data.mutations
        if (
            "value" not in container
            or isinstance(container["value"], (dict, list))
            or not any(mutation.schema_pointer.startswith("/properties/value") for mutation in mutations)
        ):
            return
        assert not any(validator.is_valid(reading) for reading in _wire_readings(container["value"])), (
            f"Valid as sent: {container['value']!r}, mutations: {mutations!r}"
        )


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("location", ["query", "header", "cookie"])
@pytest.mark.parametrize(
    "parameter_schema",
    [
        {"$ref": "#/components/schemas/Limit"},
        {"allOf": [{"$ref": "#/components/schemas/Integer"}, {"description": "Page size"}]},
    ],
    ids=["alias", "all-of-reference-with-description"],
)
def test_negative_parameter_behind_reference_is_invalid_as_sent(ctx, location, parameter_schema):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter(location, "value", parameter_schema)],
        },
        # `pattern` applies once a mutation turns the integer into a string, so most such strings read as an integer.
        components={
            "schemas": {
                "Limit": {"$ref": "#/components/schemas/Integer"},
                "Integer": {"type": "integer", "pattern": "^[0-9]+$"},
            }
        },
    )
    parameter_location = ParameterLocation(location)
    validator = make_validator(
        operation.get_parameter_set(parameter_location).items[0].validation_schema,
        operation.schema.adapter.jsonschema_validator_cls,
    )
    valid_as_sent = []

    # Type changes into a string are a small slice of the negative space.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=150)
    def test(case):
        value = (case.get_container(parameter_location) or {}).get("value")
        if isinstance(value, str) and value.isascii() and value.isdigit() and validator.is_valid(int(value)):
            valid_as_sent.append(value)

    assert valid_as_sent == []


INTEGER_ARRAY = {"type": "array", "items": {"type": "integer"}, "maxItems": 3}
BOOLEAN_ARRAY = {"type": "array", "items": {"type": "boolean"}, "maxItems": 3}
STRING_ARRAY = {"type": "array", "items": {"type": "string"}, "maxItems": 3}


def _array_wire_readings(value, separator, item_validator, prefix):
    text = "" if value is None else _wire_readings(value)[0].removeprefix(prefix)
    parts = text.split(separator) if separator else [text]
    items = [
        next((reading for reading in _wire_readings(part) if item_validator.is_valid(reading)), part) for part in parts
    ]
    return [items, []] if text == "" else [items]


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("location", "extra", "parameter_schema", "separator"),
    [
        ("path", {}, INTEGER_ARRAY, ","),
        ("path", {"style": "label", "explode": True}, INTEGER_ARRAY, "."),
        ("query", {}, INTEGER_ARRAY, None),
        ("query", {"explode": False}, INTEGER_ARRAY, ","),
        ("query", {"style": "pipeDelimited", "explode": False}, INTEGER_ARRAY, "|"),
        ("query", {"style": "spaceDelimited", "explode": False}, BOOLEAN_ARRAY, " "),
        ("query", {"style": "pipeDelimited", "explode": False}, STRING_ARRAY, "|"),
        ("header", {}, INTEGER_ARRAY, ","),
    ],
    ids=[
        "path-simple",
        "path-label-exploded",
        "query-form-exploded",
        "query-form",
        "query-pipe-delimited",
        "query-space-delimited",
        "query-pipe-delimited-strings",
        "header",
    ],
)
def test_negative_array_parameter_is_invalid_as_sent(ctx, location, extra, parameter_schema, separator):
    # Servers split the sent text into items: `0` for an integer array path parameter is `/items/0`, read as `[0]`.
    parameter = {**ctx.openapi.parameter(location, "value", parameter_schema), **extra}
    path = "/items/{value}" if location == "path" else "/items"
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]})
    validator = make_validator(parameter_schema, operation.schema.adapter.jsonschema_validator_cls)
    item_validator = make_validator(parameter_schema["items"], operation.schema.adapter.jsonschema_validator_cls)
    prefix = "." if extra.get("style") == "label" else ""
    valid_as_sent = []

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100, derandomize=True)
    def test(case):
        mutations = case.meta.phase.data.mutations
        if not any(mutation.schema_pointer.startswith("/properties/value") for mutation in mutations):
            return
        value = (case.get_container(ParameterLocation(location)) or {}).get("value", [])
        if not isinstance(value, (dict, list)) and any(
            validator.is_valid(reading) for reading in _array_wire_readings(value, separator, item_validator, prefix)
        ):
            valid_as_sent.append(value)

    assert valid_as_sent == []


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("extra", "prefix"),
    [({"style": "label", "explode": False}, "."), ({"style": "matrix", "explode": True}, ";value=")],
    ids=["label", "matrix-exploded"],
)
def test_negative_array_path_parameter_keeps_decimal_items(ctx, extra, prefix):
    # Only exploded label style splits items on `.`; elsewhere `0.0` stays one non-integer item.
    parameter = {**ctx.openapi.parameter("path", "value", INTEGER_ARRAY), **extra}
    operation = ctx.openapi.load_operation("GET /items/{value}", {"parameters": [parameter]})
    decimals = []

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100, derandomize=True)
    def test(case):
        item = str(case.path_parameters.get("value", "")).removeprefix(prefix)
        if re.fullmatch(r"-?\d+\.\d+", item):
            decimals.append(item)

    assert decimals != []


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("location", "outer", "inner"),
    [
        ("path", "csv", "csv"),
        ("path", "pipes", "csv"),
        ("path", "csv", "pipes"),
        ("query", "csv", "csv"),
        ("query", "pipes", "csv"),
        ("query", "multi", "csv"),
        ("header", "pipes", "csv"),
    ],
)
def test_negative_nested_array_parameter_is_invalid_as_sent(ctx, location, outer, inner):
    # Servers split the sent text twice: `1,2` for an array of integer arrays is read as `[[1], [2]]`.
    separators = {"csv": ",", "pipes": "|"}
    items = {"type": "array", "items": {"type": "integer"}, "collectionFormat": inner}
    schema = {"type": "array", "items": items, "collectionFormat": outer}
    parameter = {"name": "value", "in": location, "required": True, **schema}
    path = "/items/{value}" if location == "path" else "/items"
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]}, version="2.0")
    valid_as_sent = []
    invalid_as_sent = []

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100, derandomize=True)
    def test(case):
        mutations = case.meta.phase.data.mutations
        container = case.get_container(ParameterLocation(location)) or {}
        if "value" not in container or not any(
            mutation.schema_pointer.startswith("/properties/value") for mutation in mutations
        ):
            return
        value = unquote(container["value"]) if location == "path" else container["value"]
        texts = (
            value if isinstance(value, list) else [value] if outer == "multi" else str(value).split(separators[outer])
        )
        # An empty text is an empty inner array.
        numbers = [number for text in texts if text != "" for number in str(text).split(separators[inner])]
        is_valid = all(re.fullmatch(r"-?[0-9]+", number) for number in numbers)
        (valid_as_sent if is_valid else invalid_as_sent).append(value)

    assert valid_as_sent == []
    # Arrays with a wrong item among several stay negative.
    assert any(re.search(r"[,|]", str(value)) for value in invalid_as_sent)


INTEGER_MEMBER_OBJECT = {"type": "object", "properties": {"a": {"type": "integer"}}}


def _object_members_as_sent(container, extra):
    if extra.get("style") == "deepObject":
        return {key[len("value[") : -1]: item for key, item in container.items() if key.startswith("value[")}
    parts = unquote(str(container.get("value", ""))).split(",")
    return dict(zip(parts[::2], parts[1::2], strict=True)) if len(parts) % 2 == 0 else {}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("location", "extra"),
    [
        ("query", {"explode": False}),
        ("query", {"style": "deepObject", "explode": True}),
        ("path", {}),
        ("header", {}),
    ],
    ids=["query-form", "query-deep-object", "path-simple", "header"],
)
def test_negative_object_parameter_is_invalid_as_sent(ctx, location, extra):
    # A non-object goes out under an empty key: `5` for a path object is `/items/,5`, read as `{"": "5"}`.
    parameter = {**ctx.openapi.parameter(location, "value", INTEGER_MEMBER_OBJECT), **extra}
    path = "/items/{value}" if location == "path" else "/items"
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]})
    validator = make_validator(INTEGER_MEMBER_OBJECT, operation.schema.adapter.jsonschema_validator_cls)
    valid_as_sent = []

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100, derandomize=True)
    def test(case):
        mutations = case.meta.phase.data.mutations
        if not any(mutation.schema_pointer.startswith("/properties/value") for mutation in mutations):
            return
        members = _object_members_as_sent(case.get_container(ParameterLocation(location)) or {}, extra)
        if list(members) == [""] and not isinstance(members[""], (dict, list)) and validator.is_valid(members):
            valid_as_sent.append(members)

    assert valid_as_sent == []


def _array_as_received(arguments):
    return [arguments.getlist("value")]


def _repeated_text_as_received(arguments):
    # Servers pick any of the repeated values.
    return arguments.getlist("value")


def _object_as_received(arguments):
    members = arguments.to_dict()
    return [{**members, "a": reading} for reading in _wire_readings(members["a"])] if "a" in members else [members]


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("parameter_schema", "read"),
    [
        ({"type": "array", "items": {"type": "string"}, "maxItems": 3}, _array_as_received),
        (INTEGER_MEMBER_OBJECT, _object_as_received),
        ({"type": "string", "nullable": True, "maxLength": 5}, _repeated_text_as_received),
    ],
    ids=["array", "object", "nullable-string"],
)
def test_negative_exploded_query_is_invalid_as_received(ctx, parameter_schema, read):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [ctx.openapi.parameter("query", "value", parameter_schema)]}}}
    )
    received = []

    @app.route("/items")
    def items():
        received.append(read(request.args))
        return jsonify({})

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/items"]["GET"]
    validator = make_validator(parameter_schema, operation.schema.adapter.jsonschema_validator_cls)

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100, derandomize=True)
    def test(case):
        if any(mutation.schema_pointer.startswith("/properties/value") for mutation in case.meta.phase.data.mutations):
            case.call()

    assert received
    assert [readings for readings in received if any(validator.is_valid(reading) for reading in readings)] == []


@pytest.mark.hypothesis_nested
def test_negative_query_does_not_negate_annotation_keywords(ctx):
    annotation_keywords = {"default", "title", "description", "deprecated", "$comment", "readOnly", "writeOnly"}
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter(
                    "query",
                    "value",
                    {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 10,
                        "default": 5,
                        "title": "Value",
                        "description": "An integer value",
                        "deprecated": True,
                        "$comment": "Internal note",
                        "readOnly": False,
                        "writeOnly": True,
                    },
                )
            ],
        },
        version="3.1.0",
    )

    # Annotation mutations are rare enough that a small sample can miss them.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=300, derandomize=True)
    def test(case):
        mutations = case.meta.phase.data.mutations
        assert all(annotation_keywords.isdisjoint(mutation.keywords) for mutation in mutations), mutations
        description = case.meta.phase.data.description or ""
        assert all(f"`{keyword}`" not in description for keyword in annotation_keywords), description


@pytest.mark.hypothesis_nested
def test_negative_body_property_is_invalid_against_one_of_siblings(ctx):
    property_schema = {"oneOf": [{"type": "boolean"}, {"type": "null"}]}
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"value": property_schema},
                    "required": ["value"],
                }
            ),
        },
    )
    validator = make_validator(property_schema, operation.schema.adapter.jsonschema_validator_cls)

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=50, derandomize=True)
    def test(case):
        mutations = case.meta.phase.data.mutations
        if (
            not isinstance(case.body, dict)
            or "value" not in case.body
            or not any(mutation.schema_pointer.startswith("/properties/value") for mutation in mutations)
        ):
            return
        assert not validator.is_valid(case.body["value"]), f"Valid: {case.body['value']!r}, mutations: {mutations!r}"


@pytest.mark.parametrize("negated", [False, True])
@pytest.mark.parametrize(
    "body_schema",
    [
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"value": {"type": "integer", "minimum": 1}},
                "required": ["value"],
            },
        },
        {
            "type": "object",
            "properties": {"value": {"type": "array", "items": {"type": "integer"}, "minItems": 1}},
            "required": ["value"],
        },
    ],
)
@pytest.mark.hypothesis_nested
def test_boolean_not_in_negative_body_schema(ctx, body_schema, negated):
    body_schema["not"] = negated
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(body_schema),
        },
        version="3.1.0",
    )
    validator = make_validator(body_schema, operation.schema.adapter.jsonschema_validator_cls)

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10, derandomize=True)
    def test(case):
        if not isinstance(case.body, bytes):
            assert not validator.is_valid(case.body)


@pytest.mark.hypothesis_nested
def test_negating_multiple_query_params(ctx):
    operation = ctx.openapi.load_operation(
        "GET /bug",
        {
            "parameters": [
                ctx.openapi.parameter("query", "key1", {"type": "integer"}, required=False),
                ctx.openapi.parameter("query", "key2", {"type": "integer"}, required=False),
            ]
        },
    )

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100)
    def test(case):
        request = requests.PreparedRequest()
        request.prepare(**case.as_transport_kwargs(base_url="http://127.0.0.1"))
        query = urlparse(request.url).query
        if "key1" in case.query:
            assert "key1" in query, case.query
        if "key2" in case.query:
            assert "key2" in query, case.query


@pytest.mark.hypothesis_nested
def test_negative_query_undeclared_parameter_reaches_the_server(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                {
                    "name": "filter",
                    "in": "query",
                    "required": True,
                    "style": "form",
                    "explode": True,
                    "schema": {
                        "type": "object",
                        "properties": {"a": {"type": "integer"}},
                        "required": ["a"],
                        "additionalProperties": False,
                    },
                }
            ]
        },
    )

    def is_valid_on_the_wire(case):
        request = requests.PreparedRequest()
        request.prepare(**case.as_transport_kwargs(base_url="http://127.0.0.1"))
        return re.fullmatch(r"a=-?\d+", urlparse(request.url).query) is not None

    # An undeclared property drawn with an empty value takes a few hundred cases to appear.
    with pytest.raises(NoSuchExample):
        find_first(
            operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), is_valid_on_the_wire, max_examples=1000
        )


@given(data=st.data())
@settings(deadline=None, suppress_health_check=SUPPRESSED_HEALTH_CHECKS, max_examples=MAX_EXAMPLES)
def test_negative_query_respects_allow_extra_parameter_toggle(data):
    schema = {
        "type": "object",
        "properties": {"token": {"type": "string", "minLength": 5}},
        "required": ["token"],
        "additionalProperties": False,
    }
    result = data.draw(
        negative_strategy(
            schema,
            operation_label="GET /token",
            location=ParameterLocation.QUERY,
            media_type=None,
            custom_formats=get_default_format_strategies(),
            validator_cls=jsonschema_rs.Draft4Validator,
            generation_config=GenerationConfig(allow_extra_parameters=False),
        )
    )
    assert isinstance(result, GeneratedValue)
    value = result.value
    if isinstance(value, dict):
        assert "x-schemathesis-unknown-property" not in value


@pytest.mark.hypothesis_nested
def test_negative_body_respects_allow_extra_parameter_toggle(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"name": {"type": "string", "minLength": 3}},
                            "required": ["name"],
                            "additionalProperties": False,
                        }
                    ),
                }
            }
        }
    )
    schema.config.generation.update(allow_extra_parameters=False)

    # Roughly one negative body in five has an extra property; enough draws to surface it reliably.
    @run_given(case=schema["/items"]["POST"].as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=50)
    def test(case):
        if isinstance(case.body, dict):
            assert set(case.body) <= {"name"}, f"undeclared body properties: {sorted(set(case.body) - {'name'})}"


@pytest.mark.parametrize(
    ("schema", "new_type", "expected"),
    [
        ({"type": "object", "required": ["a"]}, "string", {"type": "object"}),
        ({"required": ["a"], "not": {"maxLength": 5}}, "string", {"not": {"maxLength": 5}}),
        ({"type": "integer", "not": {"minimum": 1}}, "string", {"type": "integer"}),
    ],
    ids=["drops-required", "drops-required-keeps-negation", "drops-numeric-negation"],
)
def test_prevent_unsatisfiable_schema(schema, new_type, expected):
    schema = deepclone(schema)
    prevent_unsatisfiable_schema(schema, new_type)
    assert accepts_a_value(schema)
    assert schema == expected


def test_negative_body_strings_respect_codec_and_null_byte_settings():
    # Without schema-level targets every case breaks one value of a generated valid body.
    strategy = negative_strategy(
        {"type": "object", "properties": {"a": {"type": "string", "maxLength": 3}}, "required": ["a"]},
        operation_label="POST /items",
        location=ParameterLocation.BODY,
        media_type="application/xml",
        custom_formats=get_default_format_strategies(),
        generation_config=GenerationConfig(codec="ascii", allow_x00=False),
        validator_cls=jsonschema_rs.Draft4Validator,
        target_descriptors=(),
    )

    @run_given(strategy, max_examples=10)
    def check(generated):
        assert [string for string in iter_strings(generated.value) if not string.isascii() or "\x00" in string] == []


def _mutation_context(location, media_type=None):
    return MutationContext(
        keywords={},
        non_keywords={},
        location=location,
        media_type=media_type,
        allow_extra_parameters=True,
        target_descriptors=(),
    )


ARRAY_PARAMETER = {"type": "array", "minItems": 1, "items": {"type": "string", "format": "ipv4"}}
OBJECT_PARAMETER = {
    "type": "object",
    "minProperties": 1,
    "properties": {"foo": {"type": "string", "format": "ipv4"}, "bar": {"type": "string", "format": "ipv4"}},
    "additionalProperties": False,
}
DYNAMIC_OBJECT_PARAMETER = {"type": "object", "additionalProperties": {"type": "string"}}


@pytest.mark.parametrize("explode", [True, False])
@pytest.mark.parametrize(
    ("location", "schema", "style"),
    [("query", ARRAY_PARAMETER, style) for style in ("pipeDelimited", "spaceDelimited")]
    + [("query", OBJECT_PARAMETER, "deepObject")]
    + [("query", DYNAMIC_OBJECT_PARAMETER, "form")]
    + [
        ("path", parameter, style)
        for parameter in [OBJECT_PARAMETER, ARRAY_PARAMETER]
        for style in ("simple", "label", "matrix")
    ],
)
@pytest.mark.hypothesis_nested
def test_non_default_styles(ctx, location, schema, style, explode):
    # See GH-1208
    schema = ctx.openapi.load_schema(
        {
            "/bug": {
                "get": {
                    "parameters": [
                        {
                            "name": "key",
                            "in": location,
                            "required": True,
                            "style": style,
                            "explode": explode,
                            "schema": schema,
                        },
                    ],
                }
            }
        }
    )

    @run_given(case=schema["/bug"]["get"].as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10)
    def test(case):
        assert_requests_call(case)


@pytest.mark.snapshot
def test_bundled_references(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/api/groups/migrations": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"$ref": "#/components/schemas/Object"}, media_type="multipart/form-data"
                    ),
                }
            }
        },
        components={
            "schemas": {
                "Object": {
                    "properties": {
                        "migration_type": {"$ref": "#/components/schemas/SupportedMigrations"},
                        "archive": {},
                    },
                    "type": "object",
                    "required": ["migration_type", "archive"],
                },
                "SupportedMigrations": {},
            }
        },
    )

    @app.route("/api/groups/migrations", methods=["POST"])
    def create_migration():
        return jsonify({"result": "error"}), 400

    assert (
        cli.run_openapi_app(
            app,
            "--checks=not_a_server_error",
            "--phases=fuzzing",
            "--mode=negative",
            "--suppress-health-check=filter_too_much",
        )
        == snapshot_cli
    )


@pytest.mark.hypothesis_nested
def test_negative_body_never_validates_against_its_own_schema(ctx):
    body_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 2, "maxLength": 20},
            "age": {"type": "integer", "minimum": 1, "maximum": 120},
            "tag": {"type": "string", "pattern": "^[a-z]+$"},
        },
        "required": ["name", "age", "tag"],
        "additionalProperties": False,
    }
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(body_schema),
        },
    )
    validator = jsonschema_rs.validator_for(body_schema)
    stacked = 0

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=100)
    def test(case):
        nonlocal stacked
        if len(case.meta.phase.data.mutations) > 1:
            stacked += 1
        if isinstance(case.body, bytes):
            # Raw bytes are not JSON at all, so there is nothing for the validator to accept.
            return
        assert not validator.is_valid(case.body), f"Negative body still valid: {case.body!r}"

    assert stacked, "Expected some cases to stack several mutations"


@pytest.mark.hypothesis_nested
def test_negative_format_generates_invalid_values(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items/{id}",
        {
            "parameters": [ctx.openapi.parameter("path", "id", {"type": "string", "format": "uuid"})],
        },
    )
    invalid_uuid_found = False

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10)
    def test(case):
        nonlocal invalid_uuid_found
        id_value = case.path_parameters["id"]
        if not _is_valid_uuid(id_value):
            invalid_uuid_found = True

    assert invalid_uuid_found, "Negative mode should generate invalid UUID values"


def is_valid_uuid4(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
        return parsed.version == 4
    except ValueError:
        return False


@pytest.mark.hypothesis_nested
def test_negative_custom_format_generates_invalid_values(ctx):
    schemathesis.openapi.format("uuid4", st.uuids(version=4).map(str))
    operation = ctx.openapi.load_operation(
        "GET /items/{id}",
        {
            "parameters": [ctx.openapi.parameter("path", "id", {"type": "string", "format": "uuid4"})],
        },
    )
    invalid_uuid4_found = False

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10)
    def test(case):
        nonlocal invalid_uuid4_found
        id_value = case.path_parameters["id"]
        if not is_valid_uuid4(id_value):
            invalid_uuid4_found = True

    assert invalid_uuid4_found, "Negative mode should generate invalid UUID4 values for custom formats"


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("version", ["3.0.2", "3.1.0"], ids=["openapi-30", "openapi-31"])
@pytest.mark.parametrize(
    "format",
    ["regex", "uri-reference", "uri-template", "iri-reference", "json-pointer", "hostname"],
    ids=["regex", "uri-reference", "uri-template", "iri-reference", "json-pointer", "hostname"],
)
def test_negative_format_values_violate_the_format(ctx, format, version):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body({"type": "string", "format": format}),
        },
        version=version,
    )
    validator = jsonschema_rs.Draft202012Validator({"type": "string", "format": format}, validate_formats=True)

    # Hostnames rarely come out valid by accident, so fewer examples would miss the leak.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=30)
    def test(case):
        if isinstance(case.body, str):
            assert not validator.is_valid(case.body), f"Negative body satisfies '{format}': {case.body!r}"


@pytest.mark.hypothesis_nested
def test_multiple_mutations_render_one_line_each():
    # Every applied mutation is named, so a case that violates several keywords is still reportable.
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "value": {"type": "integer"},
        },
        "required": ["name", "value"],
    }
    ctx = MutationContext(
        keywords=schema,
        non_keywords={},
        location=ParameterLocation.HEADER,
        media_type=None,
        allow_extra_parameters=False,
        target_descriptors=compute_mutation_targets(schema),
    )

    @run_given(data=st.data(), max_examples=50)
    def test(data):
        draw = data.draw
        _, metadata = ctx.mutate(draw)
        if metadata is not None and metadata.mutations:
            assert metadata.description is not None
            assert metadata.description.count("\n") == max(len(metadata.mutations) - 1, 0)


@pytest.mark.parametrize(
    "pattern",
    [
        "([\\u0009\\u000A\\u000D\\u0020-\\u007E\\u00A1-\\u00FF]){1,51200}",
        "^([^\\x00-\\x1F\\x7F-\\x9F]){1,100000}$",
        "(?!^.*--)(?!^[0-9]+$)(?!^-)(?!.*-$)^[A-Za-z0-9-]+$",
        "^[0-9a-z\\.\\-]*(?<!\\.)$",
    ],
    ids=["unicode_extended_range", "hex_escape", "negative_lookahead", "negative_lookbehind"],
)
@pytest.mark.hypothesis_nested
def test_ecma_regex_patterns(ctx, pattern):
    # Large quantifiers can exceed the validator's default regex size limit.
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "value": {"type": "string", "pattern": pattern},
                    },
                }
            ),
        },
    )

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10)
    def inner(case):
        pass


@pytest.mark.hypothesis_nested
def test_path_parameters_never_contain_slash(ctx):
    # A `/` in a path value changes the route: `/api/groups/{id}` with `foo/bar` may hit `/api/groups/{id}/{user_id}`.
    # Objects stringified with `/` in their keys produce such values.
    operation = ctx.openapi.load_operation(
        "GET /api/groups/{id}",
        {
            "parameters": [
                ctx.openapi.parameter(
                    "path",
                    "id",
                    {
                        "anyOf": [
                            {
                                "type": "string",
                                "examples": ["bqf7a2d9gbgud9a0jgfgt1ie"],
                                "pattern": "^[a-zA-Z0-9\\-]+$",
                            },
                            {"enum": ["valid-id-1", "valid-id-2"]},
                        ]
                    },
                )
            ],
        },
        version="3.0.0",
    )

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=250)
    def test(case):
        for value in case.path_parameters.values():
            assert "/" not in unquote(str(value))


@pytest.mark.hypothesis_nested
def test_path_boolean_param_is_not_coerced_to_int_alongside_integer_param(ctx):
    # The integer positive-bias must not rewrite `False` into `1` for a sibling boolean param.
    operation = ctx.openapi.load_operation(
        "GET /items/{id}/{flag}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "id", {"type": "integer"}),
                ctx.openapi.parameter("path", "flag", {"type": "boolean"}),
            ],
        },
    )

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.POSITIVE), max_examples=100)
    def test(case):
        flag = case.path_parameters["flag"]
        assert flag in {"true", "false"}, f"boolean path param became {flag!r}"


def test_negative_boolean_query_not_mutated_to_object(ctx):
    # See GH-4254. An object serializes to its key on the wire (`{"false": ...}` -> `active=false`),
    # which lenient parsers coerce back to a boolean, so the request is not a type violation.
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "active", {"type": "boolean"}, required=False),
                    ],
                }
            }
        }
    )
    schema.config.generation.update(allow_extra_parameters=False)
    operation = schema["/users"]["GET"]

    # High count: ~1 in 4 boolean negatives is an object; enough draws to surface it reliably.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=50)
    def test(case):
        value = (case.query or {}).get("active")
        assert not isinstance(value, dict), f"boolean query mutated to coercible object: {value!r}"


def _is_fractional(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        number = float(value)
    except ValueError:
        return False
    return math.isfinite(number) and not number.is_integer()


@pytest.mark.parametrize("location", ["body", "query"])
def test_negative_integer_produces_fractional_numbers(ctx, location):
    if location == "body":
        operation_schema = {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
            )
        }
    else:
        operation_schema = {"parameters": [ctx.openapi.parameter("query", "n", {"type": "integer"})]}
    operation = ctx.openapi.load_operation("POST /items", operation_schema)
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)
    values = []

    # Many runs never change the type to `number`, and which ones depends on the platform; try several seeds.
    for seed in range(20):

        @run_given(case=strategy, max_examples=100, seed=seed)
        def test(case):
            container = case.body if location == "body" else case.query
            if isinstance(container, dict) and "n" in container:
                values.append(container["n"])

        if any(_is_fractional(value) for value in values):
            break

    assert any(_is_fractional(value) for value in values)


@pytest.mark.hypothesis_nested
def test_negative_path_parameters_reject_encoded_slash_for_explicit_slash_examples(ctx):
    operation = ctx.openapi.load_operation(
        "GET /api/groups/{id}",
        {
            "parameters": [
                ctx.openapi.parameter(
                    "path",
                    "id",
                    {
                        # Explicit slash intent for positive generation
                        "example": "foo/bar",
                        "anyOf": [
                            {
                                "type": "string",
                                "examples": ["bqf7a2d9gbgud9a0jgfgt1ie"],
                                "pattern": "^[a-zA-Z0-9\\-]+$",
                            },
                            {"enum": ["valid-id-1", "valid-id-2"]},
                        ],
                    },
                )
            ],
        },
        version="3.0.0",
    )

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=80, seed=8)
    def test(case):
        for value in case.path_parameters.values():
            assert "/" not in unquote(str(value))


def test_integer_path_parameter_no_false_positive(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/device/audio/sources/{idx}": {
                "delete": {
                    "parameters": [
                        ctx.openapi.parameter(
                            "path",
                            "idx",
                            {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 9,
                            },
                        )
                    ],
                    "responses": {
                        "200": {"description": "Source was deleted correctly"},
                        "400": {"description": "Source index is not valid"},
                        "404": {"description": "Source doesn't exist"},
                    },
                }
            }
        }
    )

    @app.route("/device/audio/sources/<idx>", methods=["DELETE"])
    def delete_source(idx):
        try:
            idx_int = int(idx)
        except (ValueError, TypeError):
            return jsonify({"error": "Source index is not valid"}), 400
        if not (0 <= idx_int <= 9):
            return jsonify({"error": "Source index is not valid"}), 400
        return jsonify({"status": "deleted"}), 200

    assert (
        cli.run_openapi_app(
            app,
            "--checks=negative_data_rejection",
            "--phases=coverage",
            "--max-examples=10",
            "--suppress-health-check=filter_too_much",
        )
        == snapshot_cli
    )


def test_negative_data_rejection_enum_path_params_no_false_positive(ctx, cli, app_runner):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{kind}/{id}": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("path", "kind", {"$ref": "#/components/schemas/ItemKind"}),
                        ctx.openapi.parameter("path", "id", {"$ref": "#/components/schemas/ItemId"}),
                    ],
                    "responses": {
                        "200": {"description": "OK"},
                        "400": {"description": "Bad request"},
                    },
                }
            }
        },
        components={
            "schemas": {
                "ItemKind": {"type": "string", "enum": ["Foo", "Bar"]},
                "ItemId": {"type": "integer", "format": "int64", "minimum": 0},
            }
        },
    )

    VALID_KINDS = {"Foo", "Bar"}

    @app.route("/items/<kind>/<path:id>", methods=["POST"])
    def items(kind, id):
        if kind not in VALID_KINDS:
            return jsonify({"error": "invalid kind"}), 400
        # Python's `int` also accepts surrounding whitespace, signs, underscores, and non-ASCII digits.
        if not (id.isascii() and id.isdigit()):
            return jsonify({"error": "id must be an integer"}), 400
        if int(id) > 2**63 - 1:
            return jsonify({"error": "id out of range"}), 400
        return jsonify({"ok": True}), 200

    cli.run_and_assert(
        app_runner.openapi_url(app),
        "--checks=negative_data_rejection",
        "--mode=negative",
        "--phases=fuzzing",
        # The mutation behind the false positive is rare, so the run needs many cases to reach it.
        "--max-examples=200",
        exit_code=ExitCode.OK,
    )


@pytest.mark.snapshot(replace_invalid_component=True)
def test_negative_data_rejection_enum_path_params_non_validating_server(ctx, cli, snapshot_cli):
    # Mutations must fire for enum and integer path parameters, and the check must report them.
    app = ctx.openapi.make_flask_app(
        {
            "/items/{kind}/{id}": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("path", "kind", {"$ref": "#/components/schemas/ItemKind"}),
                        ctx.openapi.parameter("path", "id", {"$ref": "#/components/schemas/ItemId"}),
                    ],
                }
            }
        },
        components={
            "schemas": {
                "ItemKind": {"type": "string", "enum": ["Foo", "Bar"]},
                "ItemId": {"type": "integer", "format": "int64", "minimum": 0},
            }
        },
    )

    @app.route("/items/<kind>/<path:id>", methods=["POST"])
    def items(kind, id):
        return jsonify({"ok": True}), 200

    assert (
        cli.run_openapi_app(
            app,
            "--checks=negative_data_rejection",
            "--mode=negative",
            "--phases=fuzzing",
            # The mutation behind the false positive is rare, so the run needs many cases to reach it.
            "--max-examples=200",
            "--seed=42",
        )
        == snapshot_cli
    )


def test_query_param_invalid_ecma262_pattern_no_runtime_error(ctx, cli, app_runner):
    # The validator cannot compile `{,3}`, so generation drops the pattern and the rest of the schema still applies.
    # The app accepting a request without the required parameter is a real finding, not a crash.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "filter", {"type": "string", "pattern": "[A-Z]{,3}"})
                    ],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({}), 200

    result = cli.run_and_assert(
        app_runner.openapi_url(app),
        "--phases=coverage",
        "--mode=negative",
        "--checks=negative_data_rejection",
        exit_code=ExitCode.TESTS_FAILED,
    )
    assert "Runtime Error" not in result.stdout
    assert "Schema Error" not in result.stdout


def test_negative_data_rejection_array_path_param_no_false_positive(ctx, cli, app_runner):
    # A plain string violates `type: array` but reaches the server as a valid one-item array.
    app = ctx.openapi.make_flask_app(
        {
            "/get/{projects}": {
                "parameters": [
                    ctx.openapi.parameter(
                        "path",
                        "projects",
                        {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "uniqueItems": True,
                        },
                    )
                ],
                "get": {
                    "responses": {
                        "200": {"description": "OK"},
                        "422": {"description": "Error"},
                    }
                },
            }
        }
    )

    @app.route("/get/<projects>")
    def get_projects(projects):
        items = projects.split(",")
        if len(items) != len(set(items)):
            return jsonify({"error": "invalid"}), 422
        return jsonify({"ok": True}), 200

    cli.run_and_assert(
        app_runner.openapi_url(app),
        "--checks=negative_data_rejection",
        "--mode=all",
        "--phases=coverage",
        exit_code=ExitCode.OK,
    )


def test_negative_data_rejection_array_path_param_hook_rewrite_no_false_positive(ctx, cli, app_runner):
    # A `before_call` hook rewriting an array path param to a valid wire value must not trip the check.
    app = ctx.openapi.make_flask_app(
        {
            "/get/{projects}": {
                "parameters": [
                    ctx.openapi.parameter(
                        "path",
                        "projects",
                        {
                            "type": "array",
                            "examples": ["hello", "world", "hello,world"],
                            "items": {"type": "string", "enum": ["hello", "world"]},
                            "minItems": 1,
                            "uniqueItems": True,
                        },
                    )
                ],
                "get": {
                    "responses": {
                        "200": {"description": "OK"},
                        "422": {"description": "Error"},
                    }
                },
            }
        }
    )

    @app.route("/get/<projects>")
    def get_projects(projects):
        items = projects.split(",")
        valid = {"hello", "world"}
        if not items or any(i not in valid for i in items) or len(items) != len(set(items)):
            return jsonify({"error": "invalid"}), 422
        return jsonify({"ok": True}), 200

    @schemathesis.hook
    def before_call(context, case, kwargs):
        case.path_parameters = {"projects": "hello"}

    cli.run_and_assert(
        app_runner.openapi_url(app),
        "--checks=negative_data_rejection",
        "--mode=all",
        "--phases=coverage",
        exit_code=ExitCode.OK,
    )


NEGATABLE_SCHEMAS = [
    ({}, False),
    (True, False),
    ({"description": "free text"}, False),
    ({"title": "note", "example": "text"}, False),
    ({"type": "string"}, True),
    ({"minimum": 5}, True),
    ({"const": 5}, True),
    ({"not": {}}, True),
    ({"pattern": "["}, True),
    ({"format": "email"}, True),
]


@pytest.mark.parametrize(("schema", "expected"), NEGATABLE_SCHEMAS, ids=str)
def test_can_negate(schema, expected):
    # Repeated calls give the same result.
    assert [can_negate(schema), can_negate(schema)] == [expected, expected]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({"a": "x"}, True),
        ({"a": 1}, True),
        ({"a": ["", None]}, True),
        ({"a": None}, False),
        ({"a": [None]}, False),
        ({"a": []}, False),
        ({}, False),
    ],
    ids=["string", "integer", "list-with-value", "none", "list-of-none", "empty-list", "no-parameters"],
)
def test_is_non_empty_query(query, expected):
    assert is_non_empty_query(query) is expected


def test_syntax_fuzzing_sends_non_json_bytes():
    value = find_first(_with_syntax_fuzzing(st.nothing(), ParameterLocation.BODY), lambda value: True, max_examples=100)
    with pytest.raises((json.JSONDecodeError, UnicodeDecodeError)):
        json.loads(value.value)
    assert value.meta.mutations == (
        Mutation(
            path=(),
            parameter_location=ParameterLocation.BODY,
            schema_pointer="",
            channel=MutationChannel.SCHEMA,
            operator=OperatorKind.SYNTAX_FUZZING,
            keywords=(),
            parameter=None,
            original_value=None,
            new_value=None,
        ),
    )


def _operation_with_parameters(ctx, parameters, *, version="3.0.2", **kwargs):
    operation = ctx.openapi.load_operation("GET /items/{itemId}", {"parameters": parameters}, version=version, **kwargs)
    return operation


PLAIN_STRING_PARAMETER = {"name": "itemId", "in": "path", "required": True, "schema": {"type": "string"}}
PATTERN_HEADER = {
    "name": "Authorization",
    "in": "header",
    "required": True,
    "schema": {"type": "string", "pattern": r"^Bearer\s[\w-]+$"},
}
ANNOTATED_HEADER = {
    "name": "Accept",
    "in": "header",
    "required": True,
    "schema": {"type": "string", "example": "application/json;version=2018-01-01"},
}


# A path value is always a string once serialized, so no mutation operator accepts a plain string there;
# treating it as negatable spends the whole budget on cases that can never be negative.
def test_plain_string_path_parameter_does_not_exhaust_generation(ctx):
    operation = _operation_with_parameters(ctx, [PLAIN_STRING_PARAMETER, PATTERN_HEADER])
    cases = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 1)
    assert cases


@pytest.mark.parametrize("subschema", [True, False], ids=["true", "false"])
def test_boolean_header_schema(ctx, subschema):
    # Open API 3.1 lets a header be written as a boolean, which matches every value or none. The second
    # header is what makes the whole set negatable, so the boolean one is reached at all.
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("header", "X-Key", subschema, required=None),
                ctx.openapi.parameter("header", "X-Token", {"type": "string", "pattern": r"^[a-z]+$"}),
            ],
        },
        version="3.1.0",
    )
    cases = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 3)
    assert cases


def test_negative_multipart_boolean_property_with_content_type(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"file": True, "name": {"type": "string", "minLength": 2}},
                            "required": ["name"],
                        },
                        "encoding": {"file": {"contentType": "text/plain"}},
                    }
                },
            },
        },
        version="3.1.0",
    )
    cases = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 3)
    assert cases


def test_unnegatable_path_falls_back_to_positive(ctx):
    operation = _operation_with_parameters(ctx, [PLAIN_STRING_PARAMETER, ANNOTATED_HEADER])
    modes = [
        {location.value: component.mode.value for location, component in case.meta.components.items()}
        for case in generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 1)
    ]
    assert modes
    assert all(entry["path"] == "positive" and entry["header"] == "negative" for entry in modes), modes


@pytest.mark.parametrize(
    ("path_schema", "version"),
    [
        # Keywords for other types never apply to a string value.
        pytest.param({"type": "string", "properties": {"a": {"type": "integer"}}}, "3.1.0", id="properties"),
        pytest.param(
            {"type": "string", "patternProperties": {"^a": {"type": "integer"}}}, "3.1.0", id="pattern-properties"
        ),
        pytest.param(
            {"type": "string", "additionalProperties": {"type": "integer"}}, "3.1.0", id="additional-properties"
        ),
        pytest.param({"type": "string", "items": {"type": "integer"}}, "3.1.0", id="items"),
        pytest.param({"type": "string", "minimum": 3}, "3.1.0", id="minimum"),
        pytest.param({"type": "string", "prefixItems": [{"type": "integer"}]}, "3.1.0", id="prefix-items"),
        pytest.param({"type": "string", "minContains": 1}, "3.1.0", id="min-contains"),
        pytest.param({"type": "string", "maxContains": 1}, "3.1.0", id="max-contains"),
        pytest.param({"type": "string", "unevaluatedItems": False}, "3.1.0", id="unevaluated-items"),
        pytest.param({"type": "string", "unevaluatedProperties": False}, "3.1.0", id="unevaluated-properties"),
        pytest.param({"type": "string", "dependentRequired": {"a": ["b"]}}, "3.1.0", id="dependent-required"),
        pytest.param(
            {"type": "string", "dependentSchemas": {"a": {"required": ["b"]}}}, "3.1.0", id="dependent-schemas"
        ),
        # Every path value reaches the server as a string, which one of the branches accepts.
        pytest.param({"anyOf": [{"type": "string"}]}, "3.1.0", id="any-of"),
        pytest.param({"oneOf": [{"type": "string"}]}, "3.1.0", id="one-of"),
        pytest.param({"anyOf": [{"type": "string"}, {"type": "null"}]}, "3.1.0", id="any-of-null"),
        pytest.param({"anyOf": [{"type": "string"}, {"type": "integer"}]}, "3.1.0", id="any-of-integer"),
        pytest.param({"oneOf": [{"type": "string"}, {"type": "integer", "minimum": 0}]}, "3.1.0", id="one-of-integer"),
        pytest.param({"anyOf": [{"type": "integer"}, {}]}, "3.1.0", id="empty-branch"),
        pytest.param({"anyOf": [{"type": "integer"}, True]}, "3.1.0", id="true-branch"),
        pytest.param({"properties": {"x": {"minLength": 2}}}, "3.0.2", id="untyped-properties"),
        pytest.param({"type": "string", "minLength": 1, "nullable": True}, "3.0.2", id="nullable"),
        pytest.param({"type": "string", "nullable": False}, "3.0.2", id="not-nullable"),
        pytest.param({"type": "string", "format": "objectid", "x-go-name": "ID"}, "3.0.2", id="unknown-format"),
        pytest.param({"type": "string", "pattern": ".*"}, "3.0.2", id="pattern-of-any-text"),
        pytest.param({"anyOf": [{"$ref": "#/components/schemas/Id"}, {"type": "integer"}]}, "3.0.2", id="reference"),
        pytest.param(
            {"oneOf": [{"type": "string", "format": "uuid"}, {"type": "string"}]}, "3.0.2", id="overlapping-one-of"
        ),
        # Any text is a comma-separated list of strings.
        pytest.param({"type": "array", "items": {"type": "string"}}, "3.0.2", id="strings"),
    ],
)
def test_path_schema_leaves_nothing_to_negate(ctx, path_schema, version):
    operation = _operation_with_parameters(
        ctx,
        [{**PLAIN_STRING_PARAMETER, "schema": path_schema}],
        version=version,
        components={"schemas": {"Id": {"type": "string"}}},
    )
    operation.schema.config.generation.update(modes=[GenerationMode.NEGATIVE])

    with pytest.raises(SkipTest, match="Impossible to generate negative test cases"):

        @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=1)
        def test(case):
            pass


# Health checks stay on: too many filtered out cases fail the run for users.
@pytest.mark.parametrize("location", ["path", "query"])
def test_parameters_accepting_any_text_are_not_negated(ctx, location):
    names = [f"name{number}" for number in range(16)]
    any_text = [
        ctx.openapi.parameter(location, name, {"type": "string", "x-go-name": "ID"}, required=location == "path")
        for name in names
    ]
    item_id = ctx.openapi.parameter(location, "itemId", {"type": "integer"})
    path = "/" + "/".join(f"{{{name}}}" for name in [*names, "itemId"]) if location == "path" else "/items"
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [*any_text, item_id]})
    operation.schema.config.generation.update(allow_extra_parameters=False)

    @given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE))
    @settings(max_examples=10, database=None, deadline=None, derandomize=True)
    def test(case):
        values = case.path_parameters if location == "path" else case.query
        assert not re.fullmatch("-?[0-9]+", str(values.get("itemId")))

    test()


@pytest.mark.parametrize(
    ("location", "schema", "is_required"),
    [
        ("header", {"type": "array", "items": {"type": "string"}}, False),
        ("query", {"type": "string"}, False),
        ("query", {"type": "array", "items": {"type": "string"}, "minItems": 1}, False),
        # Without its only parameter the query is empty.
        ("query", {"type": "string"}, True),
    ],
    ids=["header-strings", "query-string", "query-strings", "query-required-string"],
)
def test_parameter_accepting_any_text_leaves_nothing_to_negate(ctx, location, schema, is_required):
    parameter = ctx.openapi.parameter(location, "X-Tags", schema, required=is_required)
    operation = ctx.openapi.load_operation("GET /items", {"parameters": [parameter]})
    operation.schema.config.generation.update(modes=[GenerationMode.NEGATIVE], allow_extra_parameters=False)

    with pytest.raises(SkipTest, match="Impossible to generate negative test cases"):

        @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=1)
        def test(case):
            pass


def test_limit_next_to_reference_is_negated(ctx):
    code = {"$ref": "#/components/schemas/Text", "type": "string", "maxLength": 2}
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"parameters": [ctx.openapi.parameter("query", "code", code)]},
        version="3.1.0",
        components={"schemas": {"Text": {"type": "string"}}},
    )
    operation.schema.config.generation.update(allow_extra_parameters=False)
    codes = [
        case.query["code"]
        for case in generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 10)
        if "code" in case.query
    ]
    assert codes and all(len(str(code)) > 2 for code in codes), codes


LIMIT_HEADER = {"name": "X-Limit", "in": "header", "required": True, "schema": {"type": "integer"}}
LIMIT_QUERY = {"name": "limit", "in": "query", "required": True, "schema": {"type": "integer"}}


def _load_negative_only_operation(ctx, parameters, *, dropping_hooks):
    operation = ctx.openapi.load_operation("GET /items", {"parameters": parameters})
    operation.schema.config.generation.update(modes=[GenerationMode.NEGATIVE], allow_extra_parameters=False)
    for name in dropping_hooks:
        operation.schema.hook(name)(lambda context, value: None)
    return operation


# Headers and query are sent as text, so a string of digits is still a valid integer.
@pytest.mark.parametrize(
    ("dropping_hook", "dropped", "kept", "name"),
    [("map_headers", "headers", "query", "limit"), ("map_query", "query", "headers", "X-Limit")],
    ids=["headers", "query"],
)
def test_location_dropped_by_hook_leaves_other_locations_negated(ctx, dropping_hook, dropped, kept, name):
    operation = _load_negative_only_operation(ctx, [LIMIT_HEADER, LIMIT_QUERY], dropping_hooks=[dropping_hook])
    cases = []

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10, seed=1)
    def test(case):
        cases.append(case)

    assert cases
    for case in cases:
        assert not getattr(case, dropped)
        assert not re.fullmatch("-?[0-9]+", str(getattr(case, kept).get(name))), case


@pytest.mark.parametrize(
    ("parameters", "dropping_hooks"),
    [([LIMIT_QUERY], ["map_query"]), ([LIMIT_HEADER, LIMIT_QUERY], ["map_headers", "map_query"])],
    ids=["one-location", "two-locations"],
)
def test_every_location_dropped_by_hooks_leaves_nothing_to_negate(ctx, parameters, dropping_hooks):
    operation = _load_negative_only_operation(ctx, parameters, dropping_hooks=dropping_hooks)

    with pytest.raises(SkipTest, match="Impossible to generate negative test cases"):

        @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=1)
        def test(case):
            pass


# Rejecting a stateful step would discard the whole scenario.
@pytest.mark.parametrize(
    ("body_schema", "media_type"),
    [({}, "application/json"), ({"type": "string", "format": "binary"}, "application/octet-stream")],
    ids=["any-json", "any-bytes"],
)
def test_stateful_step_with_nothing_to_negate_is_positive(ctx, body_schema, media_type):
    operation = ctx.openapi.load_operation(
        "POST /items", {"requestBody": ctx.openapi.request_body(body_schema, media_type=media_type)}
    )
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE, phase=TestPhase.STATEFUL)
    for case in generate_many(strategy, 5):
        assert case.meta.generation.mode == GenerationMode.POSITIVE
        assert case.meta.components[ParameterLocation.BODY].mode == GenerationMode.POSITIVE


def test_path_combinator_without_string_branch_is_negated(ctx):
    path_schema = {"anyOf": [{"type": "integer"}, {"type": "boolean"}]}
    operation = _operation_with_parameters(ctx, [{**PLAIN_STRING_PARAMETER, "schema": path_schema}])
    validator = make_validator(path_schema, operation.schema.adapter.jsonschema_validator_cls)
    values = []

    @run_given(case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=10)
    def test(case):
        assert case.meta.components[ParameterLocation.PATH].mode == GenerationMode.NEGATIVE
        values.append(case.path_parameters["itemId"])

    assert values
    assert not any(validator.is_valid(value) for value in values), values


def test_omitting_required_header_next_to_explicit_one_is_negative(ctx):
    # Dropping the only generated header leaves exactly the explicit headers, which is still a negative case.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "parameters": [
                ctx.openapi.parameter("header", "X-Tenant", {"type": "string"}),
                ctx.openapi.parameter("header", "X-Token", {"type": "string"}),
            ],
            "requestBody": ctx.openapi.request_body({"type": "object", "required": ["kind"]}),
        },
    )
    operation.schema.config.generation.update(modes=[GenerationMode.NEGATIVE])
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE, headers={"X-Tenant": "t"})

    find_first(
        strategy,
        lambda case: "X-Token" not in case.headers and isinstance(case.body, dict) and "kind" in case.body,
        max_examples=100,
    )


@pytest.mark.parametrize(
    ("path_parameter", "version"),
    [
        ({"schema": {"maxLength": 3}}, "3.1.0"),
        ({"schema": {"anyOf": [{"type": "integer"}, False]}}, "3.1.0"),
        ({"schema": {"type": "string", "format": "json-pointer"}}, "3.0.2"),
        ({"schema": {"type": "array", "items": {"type": "string"}, "minItems": 2}}, "3.0.2"),
        # The text `5` is JSON for a number.
        ({"content": {"application/json": {"schema": {"not": {"type": "integer"}}}}}, "3.0.2"),
    ],
    ids=["untyped", "false-branch", "known-format", "two-strings", "json"],
)
def test_path_text_is_negated(ctx, path_parameter, version):
    parameter = {"name": "itemId", "in": "path", "required": True, **path_parameter}
    operation = _operation_with_parameters(ctx, [parameter], version=version)
    modes = [
        case.meta.components[ParameterLocation.PATH].mode
        for case in generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 10)
    ]
    assert set(modes) == {GenerationMode.NEGATIVE}


@pytest.mark.parametrize(
    "header_schema",
    [
        {"type": "string", "title": "Authorization"},
        {"anyOf": [{"type": "string"}, {"type": "null"}], "title": "Authorization"},
        {"type": ["string", "null"]},
    ],
    ids=["annotated", "any-of-null", "type-list-null"],
)
def test_optional_plain_header_falls_back_to_positive(ctx, header_schema):
    # Every header value is a string on the wire, so an optional string header has nothing left to violate.
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("header", "Authorization", header_schema, required=False),
                ctx.openapi.parameter("query", "limit", {"type": "integer"}),
            ],
        },
        version="3.1.0",
    )
    modes = [
        {location.value: component.mode.value for location, component in case.meta.components.items()}
        for case in generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), MAX_EXAMPLES)
    ]
    assert modes
    assert all(entry["header"] == "positive" and entry["query"] == "negative" for entry in modes), modes


@pytest.mark.parametrize(
    "header_schema",
    [{"type": "string"}, {"type": "string", "title": "Authorization"}],
    ids=["plain", "annotated"],
)
def test_required_string_header_is_negated_by_omission(ctx, header_schema):
    header = ctx.openapi.parameter("header", "Authorization", header_schema)
    operation = _operation_with_parameters(ctx, [PLAIN_STRING_PARAMETER, header])
    cases = [
        (case.meta.components[ParameterLocation.HEADER].mode, "Authorization" in (case.headers or {}))
        for case in generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), MAX_EXAMPLES)
    ]
    assert set(cases) == {(GenerationMode.NEGATIVE, False)}


def test_negative_body_stays_invalid_when_a_sibling_has_a_format(ctx):
    # A body the schema accepts must never ship as a negative case; the leak needs a few hundred draws to surface.
    schema = ctx.openapi.load_schema(
        {
            "/x": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["txnId", "payload"],
                            "properties": {
                                "txnId": {"type": "string", "format": "uuid"},
                                "payload": {
                                    "properties": {"inner": {"type": "string", "minLength": 5}},
                                    "required": ["inner"],
                                },
                            },
                        }
                    ),
                }
            }
        }
    )
    operation = schema["/x"]["POST"]
    body = operation.body[0]
    validator = make_validator(body.unoptimized_schema, schema.adapter.jsonschema_validator_cls)

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(body.get_strategy(operation, GenerationConfig(), GenerationMode.NEGATIVE), max_examples=300)
    def test(value):
        if isinstance(value, GeneratedValue):
            value = value.value
        if not isinstance(value, dict):
            return
        assert not validator.is_valid(value), f"Negative case conforms to the schema: {value!r}"


def test_negative_declines_unbuildable_negated_body(ctx):
    # `additionalProperties: false` with an `allOf` of `if`/`then` negates to an undrawable shape; it must be declined.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "operationId": "createItem",
            "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/ExportCreateRequestRequest"}),
            "responses": {"201": {"description": "OK"}},
        },
        version="3.1.0",
        components={
            "schemas": {
                "DateFormatEnum": {"enum": ["DD/MM/YYYY", "MM/DD/YYYY", "YYYY-MM-DD"], "type": "string"},
                "EncodingEnum": {"enum": ["utf-8", "utf-8-sig", "latin-1"], "type": "string"},
                "ExportCreateRequestRequest": {
                    "type": "object",
                    "properties": {
                        "export_type": {"$ref": "#/components/schemas/ExportTypeEnum"},
                        "fmt": {"$ref": "#/components/schemas/FmtEnum"},
                        "filters": {"$ref": "#/components/schemas/ExportJobFiltersRequest"},
                        "options": {"$ref": "#/components/schemas/ExportJobOptionsRequest"},
                        "redact_pii": {"type": "boolean"},
                        "q": {"type": "string"},
                        "is_async": {"type": "boolean"},
                    },
                    "required": ["export_type"],
                    "additionalProperties": False,
                    "allOf": [
                        {
                            "if": {"properties": {"export_type": {"const": "audit_log"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv"]},
                                    "filters": {
                                        "type": "object",
                                        "properties": {
                                            "action": {"type": "string", "pattern": "\\S"},
                                            "created_at__gte": {
                                                "type": "string",
                                                "pattern": "\\S",
                                                "format": "date-time",
                                            },
                                            "created_at__lte": {
                                                "type": "string",
                                                "pattern": "\\S",
                                                "format": "date-time",
                                            },
                                            "model_name": {"type": "string", "pattern": "\\S"},
                                            "user_id": {"type": "string", "pattern": "^[0-9]+$"},
                                        },
                                        "additionalProperties": False,
                                    },
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "categories"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {"type": "object", "properties": {}, "additionalProperties": False},
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "colors"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {"type": "object", "properties": {}, "additionalProperties": False},
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "materials"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {"type": "object", "properties": {}, "additionalProperties": False},
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "orders"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {
                                        "type": "object",
                                        "properties": {
                                            "created_at__gte": {
                                                "type": "string",
                                                "pattern": "\\S",
                                                "format": "date-time",
                                            },
                                            "created_at__lte": {
                                                "type": "string",
                                                "pattern": "\\S",
                                                "format": "date-time",
                                            },
                                            "status": {"type": "string", "pattern": "\\S"},
                                        },
                                        "additionalProperties": False,
                                    },
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "products"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {"type": "object", "properties": {}, "additionalProperties": False},
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "quotes"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {
                                        "type": "object",
                                        "properties": {
                                            "created_at__gte": {
                                                "type": "string",
                                                "pattern": "\\S",
                                                "format": "date-time",
                                            },
                                            "created_at__lte": {
                                                "type": "string",
                                                "pattern": "\\S",
                                                "format": "date-time",
                                            },
                                            "status": {"type": "string", "pattern": "\\S"},
                                        },
                                        "additionalProperties": False,
                                    },
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "services"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {"type": "object", "properties": {}, "additionalProperties": False},
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "suppliers"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["csv", "json"]},
                                    "filters": {"type": "object", "properties": {}, "additionalProperties": False},
                                }
                            },
                        },
                        {
                            "if": {"properties": {"export_type": {"const": "user_gdpr"}}, "required": ["export_type"]},
                            "then": {
                                "properties": {
                                    "fmt": {"enum": ["zip"]},
                                    "filters": {
                                        "type": "object",
                                        "properties": {
                                            "client_email": {"type": "string", "pattern": "\\S", "format": "email"}
                                        },
                                        "additionalProperties": False,
                                        "required": ["client_email"],
                                    },
                                    "q": {"type": "string", "pattern": "^\\s*$"},
                                },
                                "required": ["filters"],
                            },
                        },
                    ],
                },
                "ExportJobFiltersRequest": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "created_at__gte": {"type": "string"},
                        "created_at__lte": {"type": "string"},
                        "model_name": {"type": "string"},
                        "action": {"type": "string"},
                        "user_id": {"type": "string"},
                        "client_email": {
                            "anyOf": [{"type": "string", "format": "email"}, {"type": "string", "maxLength": 0}]
                        },
                    },
                    "additionalProperties": False,
                },
                "ExportJobOptionsRequest": {
                    "type": "object",
                    "properties": {
                        "encoding": {"$ref": "#/components/schemas/EncodingEnum"},
                        "date_format": {"$ref": "#/components/schemas/DateFormatEnum"},
                        "include_headers": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                "ExportTypeEnum": {
                    "enum": [
                        "audit_log",
                        "categories",
                        "colors",
                        "materials",
                        "orders",
                        "products",
                        "quotes",
                        "services",
                        "suppliers",
                        "user_gdpr",
                    ],
                    "type": "string",
                },
                "FmtEnum": {"enum": ["csv", "json", "zip"], "type": "string"},
            }
        },
    )

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(
        case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE),
        max_examples=200,
        phases=[Phase.generate],
        seed=1,
    )
    def test(case):
        pass
