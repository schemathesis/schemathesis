import datetime
from collections import defaultdict

import jsonschema_rs
import pytest
import requests

from schemathesis.core.failures import AcceptedNegativeData, FailureGroup
from schemathesis.generation import GenerationMode
from schemathesis.generation.coverage import GenerationSession
from schemathesis.generation.meta import CoverageScenario
from schemathesis.specs.openapi.checks import negative_data_rejection
from test.apps.parameter_reader import Reading, ReadSchema, read_parameters

BASE_URL = "http://127.0.0.1"
COMPONENTS = {"schemas": {"Integer": {"type": "integer"}, "Alias": {"$ref": "#/components/schemas/Integer"}}}
SCALARS = {
    "integer": {"type": "integer"},
    "integer-bounds": {"type": "integer", "minimum": 5, "maximum": 10},
    "integer-multiple": {"type": "integer", "multipleOf": 3, "maximum": 30},
    "integer-past-2-53": {"type": "integer", "minimum": -(2**60), "maximum": 2**60},
    "multiple-past-2-53": {"type": "integer", "multipleOf": 2**54},
    "number": {"type": "number", "maximum": 10},
    "boolean": {"type": "boolean"},
    "string": {"type": "string"},
    "string-length": {"type": "string", "minLength": 2, "maxLength": 4},
    "string-min-1": {"type": "string", "minLength": 1},
    "string-pattern": {"type": "string", "pattern": "^[a-z]{2}$"},
    "string-format": {"type": "string", "format": "ipv4"},
    "enum-strings": {"type": "string", "enum": ["true", "0", "null", "a"]},
    "enum-integers": {"type": "integer", "enum": [1, 2]},
    "enum-untyped-integers": {"enum": [1, 2]},
    "enum-untyped-booleans": {"enum": [True]},
    "any-of-integer-boolean": {"anyOf": [{"type": "integer", "maximum": 10}, {"type": "boolean"}]},
    "any-of-integer-string": {"anyOf": [{"type": "integer", "maximum": 10}, {"type": "string", "maxLength": 3}]},
    "any-of-integer-ipv4": {"anyOf": [{"type": "integer"}, {"type": "string", "format": "ipv4"}]},
    "any-of-integer-pattern": {"anyOf": [{"type": "integer"}, {"type": "string", "pattern": "^[a-z]+$"}]},
    "one-of-integer-string": {"oneOf": [{"type": "integer", "minimum": 5}, {"type": "string", "minLength": 3}]},
    "one-of-number-integer": {"oneOf": [{"type": "integer"}, {"type": "number", "maximum": 3}]},
    "all-of-integer": {"allOf": [{"type": "integer"}, {"minimum": 3}]},
    "all-of-string": {"allOf": [{"type": "string"}, {"maxLength": 5}]},
    "not-integer": {"not": {"type": "integer"}},
    "not-enum": {"type": "string", "not": {"enum": ["1", "true"]}},
    "reference": {"$ref": "#/components/schemas/Alias"},
    "string-with-items": {"type": "string", "items": {"type": "integer"}},
    "integer-with-items": {"type": "integer", "items": {"type": "integer"}},
    "string-with-unique-items": {"type": "string", "uniqueItems": True},
    "boolean-enum-strings": {"type": "boolean", "enum": ["0", "1", True, False]},
    "untyped-max-length": {"maxLength": 3},
    "untyped-min-length": {"minLength": 2},
    "untyped": {},
}
NULLABLE = {
    "nullable-integer": {"type": "integer", "minimum": 5},
    "nullable-boolean": {"type": "boolean"},
    "nullable-string": {"type": "string"},
    "nullable-string-min-1": {"type": "string", "minLength": 1},
    "nullable-string-enum": {"type": "string", "enum": ["a", None]},
}
SCALARS_31 = {
    "integer-or-string-maximum": {"type": ["integer", "string"], "maximum": 10},
    "integer-or-string-length": {"type": ["integer", "string"], "maxLength": 2},
    "integer-or-boolean-maximum": {"type": ["integer", "boolean"], "maximum": 0},
    "boolean-or-string-length": {"type": ["boolean", "string"], "maxLength": 0},
    "const-integer": {"const": 5},
    "any-of-string-false": {"anyOf": [{"type": "string"}, False]},
}
ARRAYS = {
    "array-integers": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 3},
    "array-strings": {"type": "array", "items": {"type": "string", "maxLength": 4}, "maxItems": 3},
    "array-strings-open": {"type": "array", "items": {"type": "string"}},
    "array-booleans": {"type": "array", "items": {"type": "boolean"}, "maxItems": 3},
    "array-enum": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "minItems": 1},
}
REFERENCED_ARRAYS = {
    "array-reference": {"type": "array", "items": {"$ref": "#/components/schemas/Integer"}, "minItems": 2}
}
OBJECTS = {
    "object-integer": {"type": "object", "properties": {"a": {"type": "integer"}}},
    "object-required": {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]},
    "object-closed": {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False},
    "object-strings": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
}
JOINED = {"explode": False}
LABEL_OR_MATRIX = [{"style": style, "explode": explode} for style in ("label", "matrix") for explode in (False, True)]
ARRAY_STYLES = {
    "query": [{}, JOINED, {"style": "pipeDelimited", **JOINED}, {"style": "spaceDelimited", **JOINED}],
    "path": [{}, *LABEL_OR_MATRIX],
    "header": [{}, {"explode": True}],
    "cookie": [{}, JOINED],
}
OBJECT_STYLES = {**ARRAY_STYLES, "query": [{}, JOINED, {"style": "deepObject", "explode": True}]}
# Requests about the method, media type, `Accept` header or a repeated parameter, not about a parameter value.
UNRELATED_SCENARIOS = {
    "unspecified_http_method",
    "malformed_content_type",
    "unsupported_content_type",
    "malformed_accept",
    "unsatisfiable_accept",
    "unsupported_path_pattern",
    "duplicate_parameter",
}
LABEL = "valid text in a negative case"
POSITIVE_LABEL = "invalid text in a positive case"
FALSE_FAILURE = "valid request reported"
MISSED_FAILURE = "invalid request not reported"
# Known wrong labels and verdicts: schema shape -> number of requests.
KNOWN_20 = {
    "query": {
        LABEL: {
            "array-booleans": 24,
            "array-enum": 2,
            "array-integers": 10,
            "array-strings": 80,
            "array-strings-open": 80,
        },
        MISSED_FAILURE: {
            "array-booleans": 96,
            "array-enum": 110,
            "array-integers": 110,
            "array-strings": 36,
        },
    },
    "path": {
        LABEL: {
            "array-booleans": 9,
            "array-integers": 3,
            "array-strings": 32,
            "array-strings-open": 27,
        },
    },
    "header": {
        LABEL: {
            "array-booleans": 18,
            "array-integers": 6,
            "array-strings": 84,
            "array-strings-open": 72,
        },
        POSITIVE_LABEL: {
            "array-booleans": 8,
            "array-enum": 4,
            "array-integers": 8,
        },
    },
}
KNOWN_30 = {
    "query": {
        LABEL: {
            "array-booleans": 24,
            "array-enum": 2,
            "array-integers": 10,
            "array-strings": 80,
            "array-strings-open": 80,
            "integer-with-items": 2,
            "object-closed": 10,
            "object-integer": 42,
            "object-required": 4,
            "object-strings": 4,
            "string-with-items": 32,
            "string-with-unique-items": 12,
        },
        MISSED_FAILURE: {
            "array-booleans": 96,
            "array-enum": 110,
            "array-integers": 110,
            "array-reference": 168,
            "array-strings": 36,
            "object-closed": 110,
            "object-integer": 66,
            "object-required": 60,
        },
    },
    "path": {
        LABEL: {
            "array-booleans": 15,
            "array-integers": 7,
            "array-reference": 4,
            "array-strings": 56,
            "array-strings-open": 45,
            "object-integer": 52,
        },
        FALSE_FAILURE: {
            "array-booleans": 12,
            "array-integers": 6,
            "array-reference": 4,
            "array-strings": 44,
            "array-strings-open": 36,
            "object-integer": 52,
        },
    },
    "header": {
        LABEL: {
            "array-booleans": 12,
            "array-integers": 4,
            "array-strings": 56,
            "array-strings-open": 48,
            "enum-untyped-booleans": 6,
            "enum-untyped-integers": 12,
            "object-integer": 40,
            "untyped-max-length": 12,
            "untyped-min-length": 6,
        },
        FALSE_FAILURE: {
            "enum-untyped-booleans": 6,
            "enum-untyped-integers": 12,
            "untyped-max-length": 12,
            "untyped-min-length": 6,
        },
    },
    "cookie": {
        LABEL: {
            "array-booleans": 12,
            "array-integers": 4,
            "array-strings": 60,
            "array-strings-open": 48,
            "enum-untyped-booleans": 6,
            "enum-untyped-integers": 12,
            "object-integer": 40,
            "untyped-max-length": 12,
            "untyped-min-length": 6,
        },
        FALSE_FAILURE: {
            "array-booleans": 12,
            "array-integers": 4,
            "array-strings": 60,
            "array-strings-open": 48,
            "enum-untyped-booleans": 6,
            "enum-untyped-integers": 12,
            "untyped-max-length": 12,
            "untyped-min-length": 6,
        },
    },
}
# On top of the ones in 3.0.
ADDED_IN_31 = {
    "query": {
        LABEL: {
            "integer-or-boolean-maximum": 6,
            "integer-or-string-maximum": 6,
            "nullable-string-min-1": 6,
        },
        MISSED_FAILURE: {
            "any-of-string-false": 4,
        },
    },
    "path": {
        LABEL: {
            "integer-or-boolean-maximum": 4,
            "integer-or-string-maximum": 4,
        },
        FALSE_FAILURE: {
            "integer-or-boolean-maximum": 4,
        },
    },
    "header": {
        LABEL: {
            "const-integer": 6,
            "integer-or-boolean-maximum": 6,
            "integer-or-string-maximum": 6,
            "nullable-string-min-1": 6,
        },
        FALSE_FAILURE: {
            "const-integer": 6,
            "nullable-string-min-1": 6,
        },
    },
    "cookie": {
        LABEL: {
            "const-integer": 6,
            "integer-or-boolean-maximum": 6,
            "integer-or-string-maximum": 6,
            "nullable-string-min-1": 6,
        },
        FALSE_FAILURE: {
            "const-integer": 6,
            "nullable-string-min-1": 6,
        },
    },
}


def with_null(schema, version):
    if version == "3.1.0":
        return {**schema, "type": [schema["type"], "null"]}
    return {**schema, "nullable": True}


def without_nullable(schema):
    if schema.get("nullable"):
        return {"anyOf": [{key: value for key, value in schema.items() if key != "nullable"}, {"type": "null"}]}
    return schema


def iter_parameters(version, location):
    name = "X-Value" if location == "header" else "value"
    for required in (True,) if location == "path" else (True, False):
        base = {"name": name, "in": location, "required": required}
        if version == "2.0":
            for shape, schema in ARRAYS.items():
                for collection_format in ("csv", "pipes", "ssv", *(["multi"] if location == "query" else [])):
                    yield shape, [{**base, "collectionFormat": collection_format, **schema}]
            continue
        scalars = {**SCALARS, **{shape: with_null(schema, version) for shape, schema in NULLABLE.items()}}
        if version == "3.1.0":
            scalars.update(SCALARS_31)
        for shape, schema in scalars.items():
            yield shape, [{**base, "schema": schema}]
            if required:
                sibling = {"name": "flag", "in": "query", "required": True, "schema": {"type": "boolean"}}
                yield shape, [{**base, "schema": schema}, sibling]
        for shapes, styles in (({**ARRAYS, **REFERENCED_ARRAYS}, ARRAY_STYLES), (OBJECTS, OBJECT_STYLES)):
            for shape, schema in shapes.items():
                for style in styles[location]:
                    yield shape, [{**base, "schema": schema, **style}]


def read_schemas(definitions, version):
    validator_class = jsonschema_rs.Draft202012Validator if version == "3.1.0" else jsonschema_rs.Draft4Validator
    parameter_keys = {"name", "in", "required", "collectionFormat"}
    return [
        ReadSchema(
            without_nullable(
                definition.get("schema", {key: value for key, value in definition.items() if key not in parameter_keys})
            ),
            validator_class,
            COMPONENTS,
        )
        for definition in definitions
    ]


def load_operation(ctx, version, location, definitions):
    path = "/items/{value}" if location == "path" else "/items"
    head = {"swagger": "2.0"} if version == "2.0" else {"openapi": version, "components": COMPONENTS}
    operation = {"parameters": definitions, "responses": {"default": {"description": "OK"}}}
    schema = ctx.openapi.from_full_schema(
        {**head, "info": {"title": "Test", "version": "1"}, "paths": {path: {"get": operation}}}
    )
    schema.config.update(base_url=BASE_URL)
    schema.config.phases.coverage.unexpected_methods = set()
    return schema[path]["GET"]


def iter_sent_cases(operation, modes):
    # Values cached for earlier operations change what is generated, so each operation starts with empty caches.
    for case in operation.schema.iter_coverage_cases(
        operation,
        generation_modes=modes,
        generation_config=operation.schema.config.generation,
        session=GenerationSession(),
    ):
        if case.meta.phase.data.scenario.value in UNRELATED_SCENARIOS:
            continue
        kwargs = case.as_transport_kwargs(base_url=BASE_URL)
        yield (
            case,
            requests.Request(
                method=kwargs["method"],
                url=kwargs["url"],
                headers=kwargs["headers"],
                params=kwargs.get("params"),
                cookies=kwargs.get("cookies"),
            ).prepare(),
        )


def is_reported(case, request, response_factory):
    response = response_factory.requests()
    response.request = request
    response.url = request.url
    response.elapsed = datetime.timedelta(seconds=0.1)
    try:
        case.validate_response(response, checks=[negative_data_rejection])
    except (AcceptedNegativeData, FailureGroup):
        return True
    return False


def find_differences(case, request, reading, response_factory):
    if case.meta.generation.mode.is_positive:
        return [POSITIVE_LABEL] if reading is Reading.INVALID else []
    found = [LABEL] if reading is Reading.VALID else []
    if reading is Reading.VALID and is_reported(case, request, response_factory):
        found.append(FALSE_FAILURE)
    if reading is Reading.INVALID and not is_reported(case, request, response_factory):
        found.append(MISSED_FAILURE)
    return found


def collect_differences(ctx, response_factory, version, location):
    differences = defaultdict(lambda: defaultdict(list))
    for shape, definitions in iter_parameters(version, location):
        operation = load_operation(ctx, version, location, definitions)
        schemas = read_schemas(definitions, version)
        # A negative case repeating a sent value is dropped, and the modes differ in which values are sent first.
        for modes in ([GenerationMode.NEGATIVE], [GenerationMode.POSITIVE, GenerationMode.NEGATIVE]):
            for case, request in iter_sent_cases(operation, modes):
                reading = read_parameters(definitions, request, schemas)
                for kind in find_differences(case, request, reading, response_factory):
                    header = request.headers.get("X-Value") or request.headers.get("Cookie") or ""
                    scenario = CoverageScenario(case.meta.phase.data.scenario).value
                    differences[kind][shape].append(f"{scenario}: {request.path_url} {header}".strip()[:100])
    return differences


def known_differences(version, location):
    if version == "2.0":
        return KNOWN_20[location]
    known = {kind: dict(shapes) for kind, shapes in KNOWN_30[location].items()}
    if version == "3.1.0":
        for kind, shapes in ADDED_IN_31[location].items():
            known.setdefault(kind, {}).update(shapes)
    return known


@pytest.mark.parametrize(
    ("version", "location"),
    [
        (version, location)
        for version in ("2.0", "3.0.2", "3.1.0")
        for location in ("query", "path", "header", "cookie")
        if (version, location) != ("2.0", "cookie")
    ],
)
def test_labels_and_verdicts_agree_with_the_text_a_server_reads(ctx, response_factory, version, location):
    differences = collect_differences(ctx, response_factory, version, location)
    known = known_differences(version, location)
    found = {kind: {shape: len(rows) for shape, rows in shapes.items()} for kind, shapes in differences.items()}
    report = "\n".join(
        f"{kind} | {shape}: {count} found, {known.get(kind, {}).get(shape, 0)} known\n    "
        + "\n    ".join(dict.fromkeys(differences[kind][shape]))
        for kind, shapes in found.items()
        for shape, count in shapes.items()
        if count != known.get(kind, {}).get(shape, 0)
    )
    assert found == known, f"{version} {location}\n{report}"
