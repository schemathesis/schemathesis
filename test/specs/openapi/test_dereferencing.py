import gc
import json
import platform
from pathlib import Path
from typing import Any

import pytest
from flask import Flask, jsonify
from hypothesis import given
from hypothesis.errors import Unsatisfiable
from jsonschema_rs import Draft4Validator, Draft202012Validator
from werkzeug.exceptions import InternalServerError

import schemathesis
from schemathesis.core.errors import InvalidSchema, UnresolvableReference
from schemathesis.core.jsonschema import Bundler
from schemathesis.core.jsonschema.resolver import load_file_uri, make_root_resolver, resolve_reference
from schemathesis.core.result import Ok
from schemathesis.core.transforms import get_template_fields
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.specs.openapi.definitions import OPENAPI_30, OPENAPI_31, SWAGGER_20
from schemathesis.specs.openapi.stateful import dependencies
from test.utils import integer, run_given

USER_REFERENCE = {"$ref": "#/components/schemas/User"}
ELIDABLE_SCHEMA = {"description": "Test", "type": "object", "properties": {"foo": {"type": "integer"}}}


@pytest.mark.hypothesis_nested
def test_request_body_schema_reference_to_plain_name_anchor(ctx):
    operation = ctx.openapi.load_operation(
        "POST /pets",
        {
            "requestBody": ctx.openapi.request_body({"$ref": "#petName"}),
        },
        version="3.1.0",
        components={"schemas": {"Name": {"$anchor": "petName", "type": "string"}}},
    )

    assert [body.media_type for body in operation.body] == ["application/json"]

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        assert isinstance(case.body, str)


@pytest.mark.parametrize(
    ("identifier", "reference"),
    [
        ("tree", "tree"),
        ("https://example.com/schemas/tree", "tree"),
        ("schemas/tree", "tree"),
        ("./tree", "tree"),
    ],
    ids=["relative-id", "reference-relative-to-id", "reference-relative-to-relative-id", "dot-segment-id"],
)
def test_request_body_relative_reference_to_declared_id(ctx, identifier, reference):
    tree = {
        "$id": identifier,
        "type": "object",
        "properties": {"id": {"type": "integer"}, "children": {"type": "array", "items": {"$ref": reference}}},
        "required": ["id"],
    }
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(tree),
        },
        version="3.1.0",
    )
    validator = Draft202012Validator(tree)

    bodies = [case.body for case in generate_many(operation.as_strategy(), 10)]

    assert [body for body in bodies if not validator.is_valid(body)] == []


def _object_with_own_code(uri, code):
    return {
        "$id": uri,
        "type": "object",
        "properties": {"code": {"$ref": "#/$defs/Code"}},
        "required": ["code"],
        "additionalProperties": False,
        "$defs": {"Code": {"enum": [code]}},
    }


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("version", "schema", "schemas", "expected"),
    [
        ("3.1.0", _object_with_own_code("https://example.invalid/item", "alpha"), {}, {"code": "alpha"}),
        (
            "3.0.2",
            {
                "id": "https://example.invalid/item",
                "type": "object",
                "properties": {"code": {"$ref": "#/definitions/Code"}},
                "required": ["code"],
                "additionalProperties": False,
                "definitions": {"Code": {"enum": ["alpha"]}},
            },
            {},
            {"code": "alpha"},
        ),
        (
            "3.1.0",
            {
                **_object_with_own_code("https://example.invalid/outer", "alpha"),
                "properties": {
                    "code": {"$ref": "#/$defs/Code"},
                    "inner": _object_with_own_code("https://example.invalid/inner", "beta"),
                },
                "required": ["code", "inner"],
            },
            {},
            {"code": "alpha", "inner": {"code": "beta"}},
        ),
        (
            "3.1.0",
            {
                "type": "object",
                "properties": {"a": {"$ref": "https://example.invalid/a"}, "b": {"$ref": "https://example.invalid/b"}},
                "required": ["a", "b"],
                "additionalProperties": False,
            },
            {
                "A": _object_with_own_code("https://example.invalid/a", "alpha"),
                "B": _object_with_own_code("https://example.invalid/b", "beta"),
            },
            {"a": {"code": "alpha"}, "b": {"code": "beta"}},
        ),
        (
            "3.1.0",
            {"$ref": "https://example.invalid/text.json#/$defs/Code"},
            {
                "Text": {
                    "$id": "https://example.invalid/text.json",
                    "$defs": {"Code": {"type": "string", "enum": ["alpha"]}},
                }
            },
            "alpha",
        ),
    ],
    ids=["defs", "draft-4-definitions", "nested-resource", "named-resources", "fragment-of-named-resource"],
)
def test_request_body_reference_into_own_definitions_of_declared_id(ctx, version, schema, schemas, expected):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(schema),
        },
        version=version,
        components={"schemas": schemas},
    )

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        assert case.body == expected


SELF_URI = "https://example.invalid/api/openapi.json"


def test_references_to_self_uri_resolve_in_document(ctx, response_factory):
    schema = ctx.openapi.load_schema(
        {
            "/items": {"$ref": f"{SELF_URI}#/components/pathItems/Items"},
            "/items/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                }
            },
        },
        version="3.2.0",
        components={
            "pathItems": {
                "Items": {
                    "post": {
                        "parameters": [{"$ref": f"{SELF_URI}#/components/parameters/Limit"}],
                        "requestBody": {"$ref": f"{SELF_URI}#/components/requestBodies/Item"},
                        "responses": {"201": {"$ref": f"{SELF_URI}#/components/responses/Created"}},
                    }
                }
            },
            "parameters": {"Limit": ctx.openapi.parameter("query", "limit", {"enum": [5]})},
            "requestBodies": {"Item": ctx.openapi.request_body({"$ref": f"{SELF_URI}#/components/schemas/Item"})},
            "responses": {
                "Created": {
                    "description": "Created",
                    "content": {"application/json": {"schema": {"$ref": f"{SELF_URI}#/components/schemas/Item"}}},
                    "links": {"GetItem": {"$ref": f"{SELF_URI}#/components/links/GetItem"}},
                }
            },
            "links": {
                "GetItem": {
                    "operationRef": f"{SELF_URI}#/paths/~1items~1{{id}}/get",
                    "parameters": {"id": "$response.body#/id"},
                }
            },
            "schemas": {
                "Item": {
                    "type": "object",
                    "properties": {"id": {"enum": [1]}},
                    "required": ["id"],
                    "additionalProperties": False,
                }
            },
        },
        **{"$self": SELF_URI},
    )
    operation = schema["/items"]["POST"]

    assert [
        operation.is_valid_response(response_factory.requests(status_code=201, content=content))
        for content in (b'{"id": 1}', b'{"id": 2}')
    ] == [True, False]
    assert (schema.statistic.transitions.total, schema.statistic.transitions.selected) == (1, 1)

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        assert (case.query, case.body) == ({"limit": 5}, {"id": 1})


def _post_items(body_reference):
    return {
        "/items": {
            "post": {
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": body_reference}}},
                },
                "responses": {"200": {"description": "OK"}},
            }
        }
    }


def test_relative_references_resolve_against_relative_self_uri_of_file(ctx, tmp_path):
    (tmp_path / "published" / "schemas").mkdir(parents=True)
    (tmp_path / "published" / "schemas" / "item.json").write_text(json.dumps({"enum": ["alpha"]}))
    (tmp_path / "specs").mkdir()
    path = tmp_path / "specs" / "openapi.json"
    path.write_text(
        json.dumps(
            ctx.openapi.build_schema(
                _post_items("schemas/item.json"), version="3.2.0", **{"$self": "../published/openapi.json"}
            )
        )
    )
    operation = schemathesis.openapi.from_path(path)["/items"]["POST"]

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        assert case.body == "alpha"


def test_relative_references_resolve_against_self_uri_of_in_memory_document(ctx, tmp_path):
    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas" / "item.json").write_text(json.dumps({"enum": ["alpha"]}))
    operation = ctx.openapi.load_schema(
        _post_items("schemas/item.json"), version="3.2.0", **{"$self": (tmp_path / "openapi.json").as_uri()}
    )["/items"]["POST"]

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        assert case.body == "alpha"


def test_served_schema_references_resolve_against_relative_self_uri(ctx):
    paths = _post_items("schemas/item.json")
    paths["/items"]["post"]["parameters"] = [{"$ref": "/api/v1/openapi.json#/components/parameters/Limit"}]
    app = ctx.openapi.make_flask_app(
        paths,
        version="3.2.0",
        components={"parameters": {"Limit": ctx.openapi.parameter("query", "limit", {"enum": [5]})}},
        **{"$self": "/api/v1/openapi.json"},
    )

    @app.route("/api/v1/schemas/item.json")
    def item():
        return jsonify({"enum": ["alpha"]})

    api = ctx.openapi.serve(app)
    operation = schemathesis.openapi.from_url(api.schema_url)["/items"]["POST"]

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        assert (case.query, case.body) == ({"limit": 5}, "alpha")

    assert [request.path for request in api.requests] == ["/api/v1/schemas/item.json"]


def test_unreachable_document_behind_relative_reference_against_self_uri(ctx):
    schema = ctx.openapi.load_schema(
        _post_items("schemas/item.json"), version="3.2.0", **{"$self": "http://127.0.0.1:1/api/openapi.json"}
    )

    assert [str(result.err()) for result in schema.get_all_operations()] == [
        "Unresolvable reference in the schema\n\nError details:\n    Reference: schemas/item.json\n"
        "    Failed to fetch http://127.0.0.1:1/api/schemas/item.json (Connection failed)"
    ]


@pytest.mark.parametrize("version", ["2.0", "3.0.2", "3.1.0"])
def test_self_uri_names_no_document_before_open_api_3_2(ctx, version):
    schema = ctx.openapi.load_schema(
        {"/items": {"$ref": "urn:example:api#/x-paths/Items"}},
        version=version,
        **{"$self": "urn:example:api", "x-paths": {"Items": {"get": {"responses": {"200": {"description": "OK"}}}}}},
    )

    assert [str(result.err()) for result in schema.get_all_operations()] == [
        "Unresolvable reference in the schema\n\nError details:\n    Reference: urn:example:api#/x-paths/Items\n"
        "    File reference could not be resolved. Check that the file exists."
    ]


def build_schema_with_recursion(schema, definition):
    schema["paths"]["/users"] = {
        "post": {
            "description": "Test",
            "summary": "Test",
            "requestBody": {"content": {"application/json": {"schema": USER_REFERENCE}}, "required": True},
            "responses": {"200": {"description": "Test"}},
        }
    }
    schema["components"] = {"schemas": {"User": definition}}


@pytest.mark.parametrize(
    "definition",
    [
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"parent": USER_REFERENCE, "foo": {"type": "integer"}},
        },
        {"type": "array", "items": USER_REFERENCE, "maxItems": 1},
        {"type": "array", "items": [USER_REFERENCE, {"type": "integer"}], "maxItems": 1},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "children": {
                    "items": USER_REFERENCE,
                    "maxItems": 1,
                    "type": "array",
                },
            },
        },
        {"type": "object", "additionalProperties": USER_REFERENCE, "maxProperties": 1},
        {"type": "object", "additionalProperties": False, "properties": {"parent": {"allOf": [USER_REFERENCE]}}},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"parent": {"allOf": [USER_REFERENCE, {"description": "Test"}]}},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"parent": {"allOf": [USER_REFERENCE, ELIDABLE_SCHEMA]}},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"parent": {"allOf": [ELIDABLE_SCHEMA, USER_REFERENCE]}},
        },
        {"type": "array", "items": {"allOf": [USER_REFERENCE]}, "maxItems": 1},
    ],
    ids=[
        "properties",
        "items-object",
        "items-array",
        "items-inside-properties",
        "additionalProperties",
        "allOf-one-item-properties",
        "allOf-one-item-properties-with-empty-schema",
        "allOf-one-item-properties-with-elidable-schema-1",
        "allOf-one-item-properties-with-elidable-schema-2",
        "allOf-one-item-items",
    ],
)
@pytest.mark.hypothesis_nested
@pytest.mark.skipif(platform.system() == "Windows", reason="Fails on Windows due to recursion")
def test_drop_recursive_references_from_the_last_resolution_level(ctx, definition):
    raw_schema = ctx.openapi.build_schema({})
    build_schema_with_recursion(raw_schema, definition)
    schema = schemathesis.openapi.from_dict(raw_schema)

    validator = Draft4Validator({**USER_REFERENCE, "components": raw_schema["components"]})

    @run_given(case=schema["/users"]["POST"].as_strategy(), max_examples=25)
    def test(case):
        # Generated payload should be valid for the original schema (with references)
        try:
            validator.validate(case.body)
        except RecursionError:
            pass


@pytest.mark.parametrize(
    "definition",
    [
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["parent"],
            "properties": {"parent": USER_REFERENCE, "foo": {"type": "integer"}},
        },
        {"type": "array", "items": USER_REFERENCE, "minItems": 1},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "parent": {
                    "allOf": [
                        {"type": "object", "properties": {"foo": {"type": "integer"}}, "required": ["foo"]},
                        USER_REFERENCE,
                    ]
                }
            },
            "required": ["parent"],
        },
    ],
)
@pytest.mark.skipif(platform.system() == "Windows", reason="Fails on Windows due to recursion")
def test_recursion_with_no_finite_value(ctx, definition):
    # Every value these schemas allow would have to be infinitely deep
    raw_schema = ctx.openapi.build_schema({})
    build_schema_with_recursion(raw_schema, definition)
    schema = schemathesis.openapi.from_dict(raw_schema)

    with pytest.raises(Unsatisfiable):

        @run_given(case=schema["/users"]["POST"].as_strategy(), max_examples=1)
        def test(case):
            pass


@pytest.mark.skipif(platform.system() == "Windows", reason="Fails on Windows due to recursion")
def test_recursion_asserting_nothing(ctx):
    # A definition that is only a pointer back to itself never asserts anything, so any body is valid against it.
    raw_schema = ctx.openapi.build_schema({})
    build_schema_with_recursion(raw_schema, USER_REFERENCE)
    schema = schemathesis.openapi.from_dict(raw_schema)
    drawn = [case.body for case in generate_many(schema["/users"]["POST"].as_strategy(), 1)]
    assert drawn


def test_nested_recursive_references(ctx):
    operation = ctx.openapi.load_operation(
        "POST /folders",
        {
            "description": "Test",
            "summary": "Test",
            "requestBody": ctx.openapi.request_body(
                {
                    "$ref": "#/components/schemas/editFolder",
                }
            ),
            "responses": {"200": {"description": "Test"}},
        },
        components={
            "schemas": {
                "editFolder": {
                    "type": "object",
                    "properties": {
                        "parent": {"$ref": "#/components/schemas/Folder"},
                    },
                    "additionalProperties": False,
                },
                "Folder": {
                    "type": "object",
                    "properties": {
                        "folders": {"$ref": "#/components/schemas/Folders"},
                    },
                    "additionalProperties": False,
                },
                "Folders": {
                    "type": "object",
                    "properties": {
                        "folder": {
                            "allOf": [
                                {
                                    "minItems": 1,
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/Folder"},
                                }
                            ]
                        },
                    },
                    "additionalProperties": False,
                },
            }
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        pass


def _body_operation(ctx, schema, definitions=None):
    return ctx.openapi.load_operation(
        "POST /users",
        {
            "parameters": [ctx.openapi.parameter("body", "object", schema)],
        },
        version="2.0",
        definitions=definitions or {},
    )


@pytest.mark.parametrize(
    ("schema", "definitions", "is_expected"),
    [
        (
            {"$ref": "#/definitions/SimpleIntRef"},
            {"SimpleIntRef": {"type": "integer"}},
            lambda body: isinstance(body, int),
        ),
        (
            {"$ref": "#/definitions/ObjectRef"},
            {
                "ObjectRef": {
                    "required": ["id"],
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"id": {"$ref": "#/definitions/SimpleIntRef"}},
                },
                "SimpleIntRef": {"type": "integer"},
            },
            lambda body: isinstance(body["id"], int),
        ),
        (
            {"type": "object", "required": ["id"], "properties": {"id": {"$ref": "#/definitions/SimpleIntRef"}}},
            {"SimpleIntRef": {"type": "integer"}},
            lambda body: isinstance(body["id"], int),
        ),
        (
            {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"allOf": [{"$ref": "#/definitions/A"}, {"$ref": "#/definitions/B"}]}},
            },
            {
                "A": {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}},
                "B": {"type": "object", "required": ["b"], "properties": {"b": {"type": "string"}}},
            },
            lambda body: isinstance(body["id"]["a"], int) and isinstance(body["id"]["b"], str),
        ),
        (
            {"$ref": "#/definitions/NullableIntRef"},
            {"NullableIntRef": {"type": "integer", "x-nullable": True}},
            lambda body: isinstance(body, int) or body is None,
        ),
    ],
    ids=["simple", "recursive", "inner", "inner-all-of", "nullable"],
)
def test_body_reference_is_resolved(ctx, schema, definitions, is_expected):
    operation = _body_operation(ctx, schema, definitions)

    @run_given(case=operation.as_strategy(), max_examples=10)
    def test(case):
        assert is_expected(case.body), case.body


def test_path_item_reference_is_resolved(ctx):
    schema = ctx.openapi.load_schema(
        {"/users": {"$ref": "#/x-paths/UsersPath"}},
        version="2.0",
        **{
            # custom extension `x-paths` to be compliant with the spec, otherwise there is no handy place
            # to put the referenced object
            "x-paths": {
                "UsersPath": {"post": {"parameters": [ctx.openapi.parameter("body", "object", {"type": "string"})]}}
            }
        },
    )

    @run_given(case=schema["/users"]["POST"].as_strategy(), max_examples=10)
    def test(case):
        assert isinstance(case.body, str)


def test_path_item_reference_chain_is_resolved(ctx, tmp_path):
    (tmp_path / "items.json").write_text(json.dumps({"get": {"responses": {"200": {"description": "OK"}}}}))
    root = tmp_path / "root.json"
    root.write_text(
        json.dumps(
            ctx.openapi.build_schema(
                {"/items": {"$ref": "#/x-paths/alias"}}, **{"x-paths": {"alias": {"$ref": "items.json"}}}
            )
        )
    )
    schema = schemathesis.openapi.from_path(str(root))

    assert [result.ok().label for result in schema.get_all_operations()] == ["GET /items"]
    assert schema.statistic.operations.total == 1
    assert schema.find_operation_by_reference("#/paths/~1items/get").label == "GET /items"
    assert schema["/items"]["GET"].label == "GET /items"


def test_nullable_enum_without_null_keeps_null_out(ctx):
    operation = ctx.openapi.load_operation(
        "GET /users",
        {
            "parameters": [integer(name="id", required=True, enum=[1, 2], **{"x-nullable": True})],
        },
        version="2.0",
    )

    @run_given(case=operation.as_strategy(), max_examples=10)
    def test(case):
        assert case.query["id"] in (1, 2)


@pytest.mark.parametrize("extra", [{}, {"enum": ["foo", None]}], ids=["no-enum", "enum-with-null"])
@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
def test_nullable_parameters(ctx, version, extra):
    if version == "2.0":
        parameter = {"name": "id", "in": "query", "type": "string", "x-nullable": True, "required": True, **extra}
    else:
        parameter = ctx.openapi.parameter("query", "id", {"type": "string", "nullable": True, **extra})
    operation = ctx.openapi.load_operation("GET /users", {"parameters": [parameter]}, version=version)
    assert any(case.query["id"] == "null" for case in generate_many(operation.as_strategy(), 10))


def test_nullable_properties(ctx):
    operation = _body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"id": {"type": "integer", "format": "int64", "x-nullable": True}},
            "required": ["id"],
        },
    )
    assert any(case.body["id"] is None for case in generate_many(operation.as_strategy(), 10))


def test_complex_dereference(complex_schema):
    schema = schemathesis.openapi.from_path(complex_schema)
    body_definition = {
        "schema": {
            "$ref": "#/x-bundled/schema000001",
            "x-bundled": {
                "schema000001": {
                    "additionalProperties": False,
                    "description": "Test",
                    "properties": {"profile": {"$ref": "#/x-bundled/schema000002"}, "username": {"type": "string"}},
                    "required": ["username", "profile"],
                    "type": "object",
                },
                "schema000002": {
                    "additionalProperties": False,
                    "description": "Test",
                    "properties": {"id": {"type": "integer"}},
                    "required": ["id"],
                    "type": "object",
                },
            },
        }
    }
    operation = schema["/teapot"]["POST"]
    assert operation.base_url == "file:///"
    assert operation.path == "/teapot"
    assert operation.method == "post"
    assert len(operation.body) == 1
    assert operation.body[0].is_required
    assert operation.body[0].media_type == "application/json"
    assert operation.body[0].definition == body_definition
    assert operation.definition.raw == {
        "requestBody": {
            "content": {"application/json": {"schema": {"$ref": "../schemas/teapot/create.yaml#/TeapotCreateRequest"}}},
            "description": "Test.",
            "required": True,
        },
        "responses": {"default": {"$ref": "../../common/responses.yaml#/DefaultError"}},
        "summary": "Test",
        "tags": ["ancillaries"],
    }


def test_remote_reference_to_yaml(ctx, swagger_20):
    api = ctx.openapi.apps.success()
    scope, resolved = resolve_reference(swagger_20.root_resolver, f"{api.schema_url}#/info/title")
    assert scope.base_uri == api.schema_url
    assert resolved == "Test"


def assert_unique_objects(item):
    seen = set()

    def check_seen(it):
        if id(it) in seen:
            raise ValueError(f"Seen: {it!r}")
        seen.add(id(it))

    def traverse(it):
        if isinstance(it, dict):
            check_seen(it)
            for value in it.values():
                traverse(value)
        if isinstance(it, list):
            check_seen(it)
            for value in it:
                traverse(value)

    traverse(item)


def test_unique_objects_after_inlining(ctx):
    # When the schema contains deep references
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/step5"}, required=None),
            "responses": {"default": {"description": "Success"}},
        },
        components={
            "schemas": {
                "final": {"type": "object"},
                "step1": {"$ref": "#/components/schemas/final"},
                "step2": {"$ref": "#/components/schemas/step1"},
                "step3": {"$ref": "#/components/schemas/step2"},
                "step4": {"$ref": "#/components/schemas/step3"},
                "step5": {
                    "properties": {
                        "first": {"$ref": "#/components/schemas/step4"},
                        "second": {"$ref": "#/components/schemas/step4"},
                    }
                },
            }
        },
    )
    # Then inlined objects should be unique
    assert_unique_objects(operation.body[0].definition)


REFERENCE_TO_PARAM = {
    "/test": {
        "get": {
            "parameters": [
                {
                    "schema": {"$ref": "#/components/parameters/key"},
                    "name": "key",
                    "in": "query",
                    "required": True,
                }
            ],
            "responses": {"default": {"description": "Success"}},
        }
    }
}


def test_unresolvable_reference_during_generation(ctx, testdir):
    # When there is a reference that can't be resolved during generation
    # Then it should be properly reported
    schema = ctx.openapi.build_schema(
        REFERENCE_TO_PARAM,
        components={
            "parameters": {"key": {"$ref": "#/components/schemas/Key0"}},
            "schemas": {
                # The last key does not point anywhere
                **{f"Key{idx}": {"$ref": f"#/components/schemas/Key{idx + 1}"} for idx in range(8)},
            },
        },
    )
    main = testdir.mkdir("root") / "main.json"
    main.write_text(json.dumps(schema), "utf8")
    schema = schemathesis.openapi.from_path(str(main))

    with pytest.raises(InvalidSchema, match="Unresolvable reference in the schema"):
        schema["/test"]["GET"].as_strategy()


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("Key7", "Invalid Schema Object definition for `Key7`"),
        ("Key8", "Invalid Schema Object definition for `Key8`"),
    ],
)
def test_uncommon_type_in_generation(ctx, testdir, key, expected):
    # When there is a reference that leads to a non-dictionary
    # Then it should not lead to an error
    schema = ctx.openapi.build_schema(
        REFERENCE_TO_PARAM,
        components={
            "parameters": {"key": {"$ref": "#/components/schemas/Key0"}},
            "schemas": {**{f"Key{idx}": {"$ref": f"#/components/schemas/Key{idx + 1}"} for idx in range(8)}, key: None},
        },
    )
    main = testdir.mkdir("root") / "main.json"
    main.write_text(json.dumps(schema), "utf8")
    schema = schemathesis.openapi.from_path(str(main))

    with pytest.raises(Exception, match=expected):

        @given(case=schema["/test"]["GET"].as_strategy())
        def test(case):
            pass

        test()


def test_parameter_ref_chain_repeating_pointer_across_files(ctx, tmp_path):
    (tmp_path / "other.json").write_text(
        json.dumps(
            {
                "components": {
                    "parameters": {
                        "Alias": {"$ref": "#/components/parameters/Limit"},
                        "Limit": ctx.openapi.parameter("query", "limit", {"type": "integer"}),
                    }
                }
            }
        )
    )
    root = tmp_path / "root.json"
    root.write_text(
        json.dumps(
            ctx.openapi.build_schema(
                {
                    "/items": {
                        "get": {
                            "parameters": [{"$ref": "#/components/parameters/Limit"}],
                        }
                    }
                },
                components={"parameters": {"Limit": {"$ref": "other.json#/components/parameters/Alias"}}},
            )
        )
    )
    operation = schemathesis.openapi.from_path(str(root))["/items"]["GET"]

    assert [(parameter.name, parameter.location) for parameter in operation.iter_parameters()] == [("limit", "query")]


def test_global_security_schemes_with_custom_scope(ctx, testdir, cli, snapshot_cli):
    # See GH-2300
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.build_schema(
        {
            "/test": {
                "$ref": "paths/tests/test.json",
            }
        },
        components={
            "securitySchemes": {
                "bearerAuth": {
                    "$ref": "components/securitySchemes/bearerAuth.json",
                }
            }
        },
        security=[{"bearerAuth": []}],
    )
    bearer = {"type": "http", "scheme": "bearer"}
    operation = {
        "get": {
            "description": "Test",
            "operationId": "test",
            "responses": {"200": {"description": "OK"}},
        }
    }
    root = testdir.mkdir("root")
    raw_schema_path = root / "openapi.json"
    raw_schema_path.write_text(json.dumps(schema), "utf8")
    components = (root / "components").mkdir()
    paths = (root / "paths").mkdir()
    tests = (paths / "tests").mkdir()
    security_schemes = (components / "securitySchemes").mkdir()
    (security_schemes / "bearerAuth.json").write_text(json.dumps(bearer), "utf8")
    (tests / "test.json").write_text(json.dumps(operation), "utf8")

    assert (
        cli.run(
            str(raw_schema_path),
            f"--url={api.base_url}/api",
            "--checks=not_a_server_error",
            "--mode=all",
            config={"warnings": False},
        )
        == snapshot_cli
    )


def test_missing_file_in_resolution(ctx, testdir, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.build_schema({"/test": {"$ref": "paths/test.json"}})
    root = testdir.mkdir("root")
    raw_schema_path = root / "openapi.json"
    raw_schema_path.write_text(json.dumps(schema), "utf8")

    assert cli.run(str(raw_schema_path), f"--url={api.base_url}/api") == snapshot_cli


def test_malformed_file_in_resolution(ctx, app_runner, testdir, cli, snapshot_cli):
    # Operations that do not need the malformed file are still tested
    user = {"$ref": "models.yaml#/User"}
    paths = {
        "/body": {"post": {"requestBody": ctx.openapi.request_body(user)}},
        "/response": {"get": {"responses": {"200": ctx.openapi.response(user)}}},
        "/unrelated": {"get": {"responses": {"200": {"description": "OK"}}}},
    }
    app = ctx.openapi.make_permissive_flask_app(ctx.openapi.build_schema(paths))
    base_url = app_runner.openapi_url(app, path="")
    root = testdir.mkdir("root")
    (root / "models.yaml").write_text("User: {type: object}\nmalformed\nOrder: {type: object}\n", "utf8")
    schema_path = root / "openapi.json"
    schema_path.write_text(json.dumps(ctx.openapi.build_schema(paths)), "utf8")

    assert (
        cli.run(str(schema_path), f"--url={base_url}/api", "--phases=fuzzing", "--mode=positive", "--max-examples=1")
        == snapshot_cli
    )


def test_unresolvable_operation(ctx, cli, app_runner, snapshot_cli):
    paths = {
        "/test": {
            "post": {
                "$ref": "#/0",
                "responses": {
                    "default": {
                        "description": "Ok",
                    }
                },
            }
        }
    }
    schema = ctx.openapi.build_schema(paths)
    app = ctx.openapi.make_permissive_flask_app(schema)
    base_url = app_runner.openapi_url(app, path="")
    schema_path = ctx.openapi.write_schema(paths)
    assert cli.run(str(schema_path), f"--url={base_url}/api", "--phases=fuzzing") == snapshot_cli


@pytest.mark.parametrize(
    ["paths", "components"],
    [
        (
            {
                "/changes": {
                    "post": {
                        "requestBody": {
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/issue_change"}}}
                        },
                        "responses": {"default": {"description": "Ok"}},
                    }
                }
            },
            {
                "schemas": {
                    "account": {"$ref": "#/components/schemas/object"},
                    "issue": {
                        "allOf": [
                            {"$ref": "#/components/schemas/object"},
                            {"properties": {"key": {"$ref": "#/components/schemas/account"}}},
                        ]
                    },
                    "issue_change": {
                        "properties": {"key": {"$ref": "#/components/schemas/issue"}},
                        "example": {"key": 42},
                    },
                    "object": {},
                }
            },
        ),
        (
            {
                "/changes": {
                    "post": {
                        "requestBody": {
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/issue_change"}}}
                        }
                    }
                }
            },
            {
                "schemas": {
                    "issue": {
                        "allOf": [
                            {"$ref": "#/components/schemas/object"},
                            {"properties": {"key": {"$ref": "#/components/schemas/milestone"}}},
                        ]
                    },
                    "issue_change": {
                        "properties": {"key": {"$ref": "#/components/schemas/issue"}},
                        "example": {"key": 42},
                    },
                    "milestone": {"allOf": [{"$ref": "#/components/schemas/object"}]},
                    "object": {},
                }
            },
        ),
    ],
)
@pytest.mark.filterwarnings("error")
def test_multiple_hops_references(ctx, cli, snapshot_cli, paths, components):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(paths, components=components)
    # There should be no recursion error in another thread
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}/api",
            "--phases=examples",
            "--checks=not_a_server_error",
            config={"warnings": False},
        )
        == snapshot_cli
    )


@pytest.mark.filterwarnings("error")
def test_multiple_hops_references_swagger(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/items": {
                "put": {
                    "parameters": [
                        {
                            "in": "body",
                            "schema": {
                                "$ref": "#/definitions/A1",
                            },
                        }
                    ]
                }
            }
        },
        definitions={
            "A1": {
                "properties": {
                    "": {
                        "$ref": "#/definitions/A2",
                    }
                }
            },
            "A2": {
                "allOf": [
                    {"$ref": "#/definitions/allOf"},
                    {"$ref": "#/definitions/A3"},
                ]
            },
            "A3": {
                "properties": {
                    "key": {
                        "items": {"$ref": "#/definitions/A4"},
                    }
                }
            },
            "A4": {
                "properties": {
                    "key": {"$ref": "#/definitions/A5"},
                }
            },
            "A5": {"$ref": "#/definitions/allOf"},
            "allOf": {},
        },
        version="2.0",
    )
    # There should be no recursion error in another thread
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}/api",
            "--phases=examples",
            "--checks=not_a_server_error",
            config={"warnings": False},
        )
        == snapshot_cli
    )


@pytest.mark.filterwarnings("error")
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_responses_in_another_file(ctx, cli, app_runner, snapshot_cli):
    paths = {
        "/api/v1/items": {
            "get": {
                "responses": {
                    "200": {"description": "ОК"},
                    "400": {"$ref": "./schemas/responses.json#/BadRequest"},
                    "500": {"$ref": "./schemas/responses.json#/InternalServerError"},
                }
            }
        }
    }
    schema = ctx.openapi.build_schema(paths, version="3.1.0")
    app = ctx.openapi.make_permissive_flask_app(schema)
    base_url = app_runner.openapi_url(app, path="")
    schema_path = ctx.openapi.write_schema(paths, version="3.1.0")
    ctx.makefile(
        {
            "BadRequest": {"content": {"application/json": {"schema": {"$ref": "#/Error"}}}},
            "InternalServerError": {"content": {"application/json": {"schema": {"$ref": "#/Error"}}}},
            "Error": {"type": "object", "properties": {"message": {"type": "string"}}},
        },
        filename="responses",
        parent="schemas",
    )
    assert cli.run(str(schema_path), f"--url={base_url}/api") == snapshot_cli


def test_iter_when_ref_resolves_to_none_in_body(ctx):
    # Key0 -> Key1 -> Key2 -> Key3 (None)
    schema = ctx.openapi.load_schema(
        {
            "/test": {
                "get": {
                    "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Key0"}),
                }
            }
        },
        components={
            "schemas": {
                **{f"Key{idx}": {"$ref": f"#/components/schemas/Key{idx + 1}"} for idx in range(3)},
                "Key3": None,
            }
        },
    )

    # Should not fail
    for _ in schema.get_all_operations():
        pass


def test_resolve_large_schema(ctx, tmp_path):
    path = tmp_path / "openapi3.json"
    path.write_text(json.dumps(OPENAPI_30))
    schema = ctx.openapi.load_schema(
        {
            "/": {
                "get": {
                    "summary": "OpenAPI description (this document)",
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "$ref": path.as_uri(),
                            },
                            media_type="application/openapi+json",
                        )
                    },
                }
            }
        },
        version="3.0.3",
    )

    # Should not fail
    for _ in schema.get_all_operations():
        pass


@pytest.mark.parametrize(
    "kind",
    ["html", "500", "number"],
    ids=["html_instead_of_yaml", "500", "number"],
)
def test_remote_ref_fails(ctx, kind, cli, app_runner, snapshot_cli):
    app = Flask(__name__)
    path = "/external/schemas/user.yaml"
    base_url = ""

    def operation(reference):
        return {"get": {"requestBody": ctx.openapi.request_body({"$ref": reference})}}

    @app.route("/openapi.json")
    def openapi():
        return jsonify(
            ctx.openapi.build_schema(
                {"/test": operation(f"{base_url}{path}#/User"), "/relative": operation(f"{path[1:]}#/User")}
            )
        )

    if kind == "html":

        @app.route(path)
        def external():
            html = "<!doctype html><html><title>Not YAML</title><body>Oops</body></html>"
            return html, 200, {"Content-Type": "text/html"}

    elif kind == "500":

        @app.route(path)
        def external():
            raise InternalServerError

    elif kind == "number":

        @app.route(path)
        def external():
            return jsonify(42)

    schema_url = app_runner.openapi_url(app)
    base_url = schema_url.removesuffix("/openapi.json")

    assert (
        cli.run(
            schema_url,
            "--phases=fuzzing",
            "--checks=not_a_server_error",
            config={"warnings": False},
        )
        == snapshot_cli
    )


def test_remote_ref_missing_fragment_reports_document_url(ctx, cli, app_runner, snapshot_cli):
    app = Flask(__name__)
    path = "/external/parameters.json"
    base_url = ""

    @app.route("/openapi.json")
    def openapi():
        return jsonify(
            ctx.openapi.build_schema(
                {
                    "/test": {
                        "get": {
                            "parameters": [
                                ctx.openapi.parameter("query", "key", {"$ref": f"{base_url}{path}#/Missing"})
                            ],
                        }
                    }
                }
            )
        )

    @app.route(path)
    def external():
        return jsonify({"Other": {"schema": {"type": "string"}}})

    schema_url = app_runner.openapi_url(app)
    base_url = schema_url.removesuffix("/openapi.json")

    assert (
        cli.run(
            schema_url,
            "--phases=fuzzing",
            "--checks=not_a_server_error",
            config={"warnings": False},
        )
        == snapshot_cli
    )


def _query_parameter(**kwargs):
    return {"name": "q", "in": "query", "schema": {"type": "string"}, **kwargs}


@pytest.fixture
def local_file(tmp_path):
    path = tmp_path / "secret.txt"
    path.write_text("local-secret")
    return path


@pytest.mark.parametrize(
    ("get_reference", "extra"),
    [
        (lambda path: path.as_uri(), {}),
        (str, {"$self": "urn:example:api"}),
        (str, {"$self": "file:///openapi.json"}),
        (lambda _: "/external.json#/example", {}),
    ],
    ids=["file-uri", "path-with-urn-self", "path-with-file-self", "through-another-document"],
)
def test_served_schema_can_not_reference_local_files(ctx, local_file, get_reference, extra):
    examples = {"a": {"$ref": get_reference(local_file)}}
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [_query_parameter(examples=examples)]}}}, version="3.2.0", **extra
    )

    @app.route("/external.json")
    def external():
        return jsonify({"example": {"$ref": local_file.as_uri()}})

    operation = schemathesis.openapi.from_url(ctx.openapi.serve(app).schema_url)["/items"]["GET"]

    with pytest.raises(UnresolvableReference, match="Schemas loaded over HTTP can not reference local files"):
        operation.get_strategies_from_examples()


@pytest.mark.parametrize(
    "definition",
    [
        {"get": {"parameters": [_query_parameter(examples={"a": {"$ref": "{base}#/example"}})]}},
        {"get": {"parameters": [{"$ref": "{base}#/parameter"}]}},
        {"post": {"requestBody": {"$ref": "{base}#/body"}}},
        {"post": {"requestBody": {"content": {"text/plain": {"$ref": "{base}#/mediaType"}}}}},
        {"$ref": "{base}#/pathItem"},
    ],
    ids=["example", "parameter", "body", "media-type", "path-item"],
)
def test_served_document_can_not_reference_local_files(ctx, app_runner, local_file, definition):
    examples = {"a": {"$ref": local_file.as_uri()}}
    media_type = {"schema": {"type": "string"}, "examples": examples}
    parameter = _query_parameter(examples=examples)
    app = Flask(__name__)

    @app.route("/external.json")
    def external():
        return jsonify(
            {
                "example": examples["a"],
                "parameter": parameter,
                "mediaType": media_type,
                "body": {"content": {"text/plain": media_type}},
                "pathItem": {"get": {"parameters": [parameter], "responses": {"200": {"description": "OK"}}}},
            }
        )

    base = app_runner.openapi_url(app, path="/external.json")
    paths = json.loads(json.dumps({"/items": definition}).replace("{base}", base))
    [operation] = [result.ok() for result in ctx.openapi.load_schema(paths, version="3.2.0").get_all_operations()]

    with pytest.raises(UnresolvableReference, match="Schemas loaded over HTTP can not reference local files"):
        operation.get_strategies_from_examples()


def test_local_files_are_not_sent_to_the_server_of_the_schema(ctx, cli, local_file, snapshot_cli):
    reference = {"$ref": local_file.as_uri()}
    app = ctx.openapi.make_flask_app(
        {
            "/example": {"get": {"parameters": [_query_parameter(examples={"a": reference})]}},
            "/schema": {"get": {"parameters": [_query_parameter(schema=reference, required=True)]}},
        }
    )
    app.add_url_rule("/example", "example", lambda: jsonify({}))
    api = ctx.openapi.serve(app)

    result = cli.run(api.schema_url, "--phases=examples,fuzzing", "--max-examples=1", "--mode=positive")

    assert [request.path for request in api.requests if "local-secret" in str(request.query)] == []
    assert result == snapshot_cli


@pytest.mark.hypothesis_nested
def test_bundling_cache_with_shared_references(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "put": {
                    "parameters": [
                        {"name": "key", "in": "path", "type": "string"},
                        {"in": "body", "schema": {"$ref": "#/definitions/Connection"}},
                    ]
                }
            }
        },
        version="2.0",
        definitions={
            "Connection": {
                "allOf": [{"$ref": "#/definitions/Resource"}],
                "properties": {"key": {"properties": {"api": {"$ref": "#/definitions/ExpandedParent[ApiEntity]"}}}},
            },
            "ExpandedParent[ApiEntity]": {"$ref": "#/definitions/Resource"},
            "Resource": {},
        },
    )

    operation = next(schema.get_all_operations()).ok()

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        pass


@pytest.mark.hypothesis_nested
def test_bundling_cache_returns_independent_copies(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/path1": {
                "get": {
                    "parameters": [
                        {"in": "body", "schema": {"$ref": "#/definitions/Model"}},
                    ]
                }
            },
            "/path2": {
                "post": {
                    "parameters": [
                        {"in": "body", "schema": {"$ref": "#/definitions/Model"}},
                    ]
                }
            },
        },
        version="2.0",
        definitions={
            "Model": {"type": "object", "properties": {"id": {"type": "integer"}}},
        },
    )

    operations = list(schema.get_all_operations())

    first_operation = operations[0].ok()
    second_operation = operations[1].ok()

    @run_given(case=first_operation.as_strategy(), max_examples=1)
    def test1(case):
        pass

    @run_given(case=second_operation.as_strategy(), max_examples=1)
    def test2(case):
        pass


def test_nested_external_refs_with_relative_paths(ctx):
    # See GH-3361
    schema_path = ctx.openapi.write_schema(
        {"/media": {"$ref": "media/feed.json#/paths/Feed"}},
        version="3.1.0",
    )

    # types.json - sibling to parameters.json
    ctx.makefile({"MetaPage": {"type": "integer", "minimum": 1, "maximum": 100}}, filename="types")

    # parameters.json - references types.json (sibling file)
    ctx.makefile(
        {"Page": ctx.openapi.parameter("query", "page", {"$ref": "types.json#/MetaPage"}, required=None)},
        filename="parameters",
    )

    # media/feed.json - references ../parameters.json (parent directory)
    ctx.makefile(
        {
            "paths": {
                "Feed": {
                    "get": {
                        "operationId": "media.feed",
                        "responses": {"200": {"description": "OK"}},
                        "parameters": [{"$ref": "../parameters.json#/Page"}],
                    }
                }
            }
        },
        filename="feed",
        parent="media",
    )

    schema = schemathesis.openapi.from_path(str(schema_path))

    # Should successfully iterate operations without reference resolution errors
    operations = list(schema.get_all_operations())
    assert len(operations) == 1

    result = operations[0]
    assert isinstance(result, Ok)

    operation = result.ok()
    assert operation.path == "/media"
    assert operation.method == "get"

    params = list(operation.iter_parameters())
    assert len(params) == 1
    assert params[0].name == "page"


def test_nested_external_refs_in_request_body(ctx):
    # Similar to GH-3361 but for requestBody in OpenAPI 3.x
    schema_path = ctx.openapi.write_schema(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "requestBody": {"$ref": "requests/body.json#/CreateItem"},
                }
            }
        },
        version="3.1.0",
    )

    # types.json - in root, sibling to schema.json
    ctx.makefile(
        {"Item": {"type": "object", "properties": {"name": {"type": "string"}}}},
        filename="types",
    )

    # requests/body.json - references ../types.json
    ctx.makefile(
        {"CreateItem": ctx.openapi.request_body({"$ref": "../types.json#/Item"})},
        filename="body",
        parent="requests",
    )

    schema = schemathesis.openapi.from_path(str(schema_path))

    operations = list(schema.get_all_operations())
    assert len(operations) == 1

    result = operations[0]
    assert isinstance(result, Ok)

    operation = result.ok()
    assert operation.path == "/items"
    assert operation.method == "post"
    assert len(operation.body) == 1


def test_nested_external_refs_in_response_for_stateful(ctx):
    # Response schemas with nested external refs should resolve correctly for stateful testing
    schema_path = ctx.openapi.write_schema(
        {
            "/items": {
                "get": {
                    "operationId": "getItems",
                    "responses": {"200": {"$ref": "responses/item.json#/ItemResponse"}},
                }
            }
        },
        version="3.1.0",
    )

    # types.json - in root
    ctx.makefile(
        {"Item": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}},
        filename="types",
    )

    # responses/item.json - references ../types.json
    ctx.makefile(
        {"ItemResponse": ctx.openapi.response({"$ref": "../types.json#/Item"}, description="Success")},
        filename="item",
        parent="responses",
    )

    schema = schemathesis.openapi.from_path(str(schema_path))

    graph = dependencies.analyze(schema)

    assert {name: resource.fields for name, resource in graph.resources.items()} == {"Item": ["id", "name"]}


def test_nested_external_refs_in_array_items_for_stateful(ctx):
    # Nested $refs inside array items should resolve correctly for stateful testing
    schema_path = ctx.openapi.write_schema(
        {
            "/items": {
                "get": {
                    "operationId": "getItems",
                    "responses": {"200": {"$ref": "responses/list.json#/ListResponse"}},
                }
            }
        },
        version="3.1.0",
    )

    # types.json - in root
    ctx.makefile(
        {"Item": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}},
        filename="types",
    )

    # responses/list.json - has array with items referencing ../types.json
    ctx.makefile(
        {
            "ListResponse": ctx.openapi.response(
                {
                    "type": "object",
                    "properties": {"items": {"type": "array", "items": {"$ref": "../types.json#/Item"}}},
                },
                description="Success",
            )
        },
        filename="list",
        parent="responses",
    )

    schema = schemathesis.openapi.from_path(str(schema_path))

    graph = dependencies.analyze(schema)

    assert {name: resource.fields for name, resource in graph.resources.items()} == {"Item": ["id", "name"]}


@pytest.mark.hypothesis_nested
def test_prefix_items_with_ref(ctx):
    operation = ctx.openapi.load_operation(
        "PATCH /v1/customers/",
        {
            "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/CustomerUpdate"}),
        },
        version="3.1.0",
        components={
            "schemas": {
                "CustomerUpdate": {
                    "properties": {
                        "key": {
                            "anyOf": [
                                {
                                    "prefixItems": [{"$ref": "#/components/schemas/TaxIDFormat"}],
                                    "minItems": 2,
                                    "maxItems": 2,
                                    "type": "array",
                                },
                                {"type": "null"},
                            ]
                        }
                    },
                    "type": "object",
                },
                "TaxIDFormat": {"type": "string"},
            }
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=50)
    def test(case):
        key = case.body.get("key")
        if key is not None:
            assert isinstance(key, list)
            assert len(key) == 2
            assert isinstance(key[0], str)


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("version", "body_schema"),
    [
        (
            "3.0.2",
            {
                "$schema": "http://json-schema.org/draft/2019-09/schema",
                "type": "object",
                "properties": {"args": {"$ref": "#/components/schemas/Scalar"}},
                "$defs": {
                    "inListOperands": {
                        "type": "array",
                        "items": [
                            {"$ref": "#/components/schemas/Scalar"},
                            {"type": "array", "items": {"$ref": "#/components/schemas/Scalar"}},
                        ],
                    }
                },
            },
        ),
        (
            "3.1.0",
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {"args": {"type": "array", "prefixItems": [{"$ref": "#/components/schemas/Scalar"}]}},
            },
        ),
        (
            "3.1.0",
            {
                "type": "object",
                "required": ["filter"],
                "properties": {
                    "filter": {
                        "$schema": "https://json-schema.org/draft/2020-12/schema",
                        "type": "array",
                        "prefixItems": [{"$ref": "#/components/schemas/Scalar"}],
                    }
                },
            },
        ),
    ],
    ids=["draft-2019-09-tuple-items", "draft-2020-12-prefix-items", "nested-draft-2020-12-prefix-items"],
)
def test_embedded_schema_dialect_declaration(ctx, version, body_schema):
    # Generation schemas are rewritten into Draft 4/7 shapes, so a `$schema` left over from an
    # embedded JSON Schema resource makes them meta-validate against a dialect they no longer match.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(body_schema),
        },
        version=version,
        components={"schemas": {"Scalar": {"type": "string"}}},
    )

    @run_given(case=operation.as_strategy(), max_examples=5)
    def test(case):
        assert isinstance(case.body, dict)


def test_external_path_items_reparsed_after_document_eviction(ctx):
    # See GH-4414. Specs with many external files evict documents mid-run; re-reading them must not
    # let one operation pick up another's path parameter.
    count = 100
    schema_path = ctx.openapi.write_schema(
        {f"/items/{index}/{{op{index}_id}}": {"$ref": f"./paths/op{index}.json"} for index in range(count)},
        version="3.0.3",
    )
    directory = Path(str(schema_path)).parent / "paths"
    directory.mkdir()
    for index in range(count):
        (directory / f"op{index}.json").write_text(
            json.dumps(
                {
                    "get": {
                        "parameters": [ctx.openapi.parameter("path", f"op{index}_id", {"type": "string"})],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            )
        )

    schema = schemathesis.openapi.from_path(str(schema_path))

    corrupted = []
    for _ in range(3):
        for result in schema.get_all_operations():
            assert isinstance(result, Ok)
            operation = result.ok()
            names = {parameter.name for parameter in operation.path_parameters}
            if names != set(get_template_fields(operation.path)):
                corrupted.append((operation.label, sorted(names)))
        # Eviction is size-driven, so drop the cached documents outright to reach the same state
        # without a spec large enough to overflow it.
        load_file_uri.cache_clear()
        gc.collect()
    assert corrupted == []


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("version", "accepts_body_without_extra"),
    [("3.1.0", False), ("3.0.3", True)],
    ids=["siblings-apply", "siblings-ignored"],
)
def test_top_level_body_ref_siblings(ctx, version, accepts_body_without_extra):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "$ref": "#/components/schemas/Base",
                            "properties": {"extra": {"type": "integer"}},
                            "required": ["extra"],
                        }
                    ),
                }
            }
        },
        version=version,
        components={
            "schemas": {"Base": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}}
        },
    )
    body = schema["/items"]["POST"].body[0]
    bodies = [case.body for case in generate_many(schema["/items"]["POST"].as_strategy(), 10)]

    assert body.is_valid({"a": "x"}) is accepts_body_without_extra
    assert [value for value in bodies if not body.is_valid(value)] == []


def _strip_remote_refs(value: Any) -> Any:
    if isinstance(value, dict):
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith(("http://", "https://")):
            return {}
        return {key: _strip_remote_refs(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_strip_remote_refs(item) for item in value]
    return value


@pytest.mark.parametrize("schema", [SWAGGER_20, OPENAPI_30, OPENAPI_31])
def test_bundles_open_api_schemas(schema):
    # Smoke test: official meta-schemas bundle without errors. Remote refs are stripped
    # so the test stays offline.
    schema = _strip_remote_refs(schema)
    resolver = make_root_resolver(schema)
    Bundler().bundle(schema, resolver)
