import io
import json
import platform
from decimal import Decimal

import jsonschema_rs
import pytest
import requests
import yaml
from fastapi import FastAPI
from flask import Flask, Response, jsonify

import schemathesis
from schemathesis.core.errors import InvalidSchema, LoaderError, OperationNotFound
from schemathesis.core.failures import Failure
from schemathesis.core.jsonschema.resolver import make_root_resolver, resolve_reference
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.result import Err, Ok
from schemathesis.core.transport import Response as HTTPResponse
from schemathesis.engine import events
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.openapi.checks import JsonSchemaError
from schemathesis.specs.openapi import adapter
from test.utils import EventStream, make_schema, run_given


@pytest.mark.parametrize("base_path", ["/v1", "/v1/"])
def test_base_path_suffix(swagger_20, base_path):
    swagger_20.raw_schema["basePath"] = base_path
    assert swagger_20.base_path == "/v1/"
    assert swagger_20.specification.name == "Open API 2.0"
    assert swagger_20.specification.version == "2.0"


@pytest.mark.parametrize(
    ("server", "base_path"),
    [
        (
            [
                {
                    "url": "https://api.example.com/{basePath}/foo/{bar}",
                    "variables": {"basePath": {"default": "v1"}, "bar": {"default": "bar"}},
                }
            ],
            "/v1/foo/bar/",
        ),
        ([], "/"),
    ],
)
def test_open_api_base_path(openapi_30, server, base_path):
    openapi_30.raw_schema["servers"] = server
    assert openapi_30.base_path == base_path


def test_open_api_specification(openapi_30):
    assert openapi_30.specification.name == "Open API 3.0.0"
    assert openapi_30.specification.version == "3.0.0"


def test_resolving_multiple_files(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/teapot": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("body", "user", {"$ref": "test/data/petstore_v2.yaml#/definitions/User"})
                    ],
                }
            }
        },
        version="2.0",
        host="127.0.0.1:8888",
        schemes=["http"],
        produces=["application/json"],
    )
    assert len(schema["/teapot"]["post"].body) == 1
    body = schema["/teapot"]["post"].body[0]
    assert body.media_type == "application/json"
    assert body.definition == {
        "name": "user",
        "in": "body",
        "required": True,
        "schema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "format": "int64"},
                "username": {"type": "string"},
                "firstName": {"type": "string"},
                "lastName": {"type": "string"},
                "email": {"type": "string"},
                "password": {"type": "string"},
                "phone": {"type": "string"},
                "userStatus": {"type": "integer", "format": "int32", "description": "User Status"},
            },
            "xml": {"name": "User"},
        },
    }


def test_resolving_relative_files():
    schema = schemathesis.openapi.from_path("test/data/relative_files/main.yaml")
    operations = list(schema.get_all_operations())
    errors = [op.err() for op in operations if isinstance(op, Err)]
    assert not errors


def test_in_memory_schemas_have_isolated_resolver_caches():
    # Creating a second in-memory resolver must not corrupt the first one's lookups.
    schema_a = {"definitions": {"A": {"type": "string"}, "Broken": {"$ref": "./missing.json#/x"}}}
    schema_b = {"definitions": {"B": {"type": "integer"}}}

    resolver_a = make_root_resolver(schema_a)
    make_root_resolver(schema_b)
    _, value_a = resolve_reference(resolver_a, "#/definitions/A")
    assert value_a == {"type": "string"}


def test_in_memory_schema_with_relative_external_ref(ctx):
    # Broken external refs such as `./other.json#/...` still load; resolution waits until the schema is used.
    schema = ctx.openapi.load_schema(
        {"/users": {"get": {"responses": {"200": {"schema": {"$ref": "#/definitions/Container"}}}}}},
        version="2.0",
        definitions={
            "Container": {
                "type": "object",
                "properties": {"peering": {"$ref": "./other.json#/definitions/Peering"}},
            }
        },
    )
    operations = list(schema.get_all_operations())
    assert len(operations) == 1
    assert isinstance(operations[0], Ok)


def test_schema_parsing_error(ctx, simple_schema):
    simple_schema["paths"]["/users"]["get"]["parameters"] = [{"$ref": "#/definitions/SimpleIntRef"}]
    simple_schema["paths"]["/foo"] = {"post": RESPONSES}
    # Schema validation misses the unresolvable reference.
    schema = ctx.openapi.load_schema(
        simple_schema["paths"],
        version=simple_schema["swagger"],
        info=simple_schema["info"],
        host=simple_schema["host"],
        basePath=simple_schema["basePath"],
        schemes=simple_schema["schemes"],
    )
    operations = list(schema.get_all_operations())
    assert len(operations) == 2
    errors = [op.err() for op in operations if isinstance(op, Err)]
    assert len(errors) == 1
    assert errors[0].path == "/users"
    assert errors[0].method == "get"
    oks = [op.ok() for op in operations if isinstance(op, Ok)]
    assert len(oks) == 1
    assert oks[0].path == "/foo"
    assert oks[0].method == "post"


def test_missing_paths_schema_error(ctx, simple_schema):
    del simple_schema["paths"]
    schema = ctx.openapi.load_schema(
        simple_schema.get("paths"),
        version=simple_schema["swagger"],
        info=simple_schema["info"],
        host=simple_schema["host"],
        basePath=simple_schema["basePath"],
        schemes=simple_schema["schemes"],
    )
    (result,) = schema.get_all_operations()
    error = result.err()
    assert (error.path, error.method) == (None, None)
    assert '"paths" is a required property' in str(error)


def test_invalid_parameter_schema_type(ctx):
    operation = ctx.openapi.load_operation(
        "GET /users", {"parameters": [{"name": "filter", "in": "query", "schema": ["invalid", "list"]}]}
    )
    with pytest.raises(InvalidSchema, match="Can not generate data for query parameter"):
        _ = operation.query[0].optimized_schema


@pytest.mark.parametrize("info", [None, "oops", {"title": ["API"]}], ids=["null", "string", "non-string-title"])
def test_malformed_info_has_no_title(info):
    assert schemathesis.openapi.from_dict({"openapi": "3.0.0", "info": info, "paths": {}}).title is None


def test_no_paths_on_openapi_3_1(ctx):
    schema = ctx.openapi.load_schema(None, version="3.1.0")
    assert list(schema.get_all_operations()) == []


def test_operation_lookup_without_paths_on_openapi_3_1(ctx):
    schema = ctx.openapi.load_schema(
        None,
        version="3.1.0",
        # Webhook-only schemas are valid in 3.1+
        webhooks={
            "UserCreated": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"id": {"type": "integer"}}}, required=None
                    ),
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    )
    with pytest.raises(OperationNotFound, match="/users"):
        schema["/users"]


def test_openapi_3_2(ctx):
    schema = ctx.openapi.load_schema({}, version="3.2.0")
    assert schema.adapter is adapter.v3_2
    assert schema.specification.name == "Open API 3.2.0"
    assert schema.specification.version == "3.2.0"


def test_no_paths_on_openapi_3_2(ctx):
    schema = ctx.openapi.load_schema(None, version="3.2.0")
    assert list(schema.get_all_operations()) == []


def test_openapi_3_2_smoke(ctx):
    schema = ctx.openapi.load_schema(
        {"/users": {"get": {}}},
        version="3.2.0",
    )
    operations = list(schema.get_all_operations())
    assert len(operations) == 1
    assert operations[0].ok().path == "/users"
    assert operations[0].ok().method == "get"


def test_openapi_3_2_querystring_parameter_is_collected(ctx):
    operation = ctx.openapi.load_operation(
        "GET /search",
        {
            "parameters": [
                {
                    "name": "ignored",
                    "in": "querystring",
                    "required": True,
                    "content": {
                        "application/x-www-form-urlencoded": {
                            "schema": {
                                "type": "object",
                                "properties": {"q": {"type": "string"}},
                                "required": ["q"],
                            }
                        }
                    },
                }
            ],
        },
        version="3.2.0",
    )
    assert len(operation.query.items) == 1
    assert operation.query.items[0].definition["in"] == "querystring"
    assert operation.query.items[0].location == ParameterLocation.QUERY


ITEM = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"], "additionalProperties": False}
MEDIA_TYPE_COMPONENTS = {"mediaTypes": {"Item": {"schema": ITEM}}}
REFERENCED_CONTENT = {"application/json": {"$ref": "#/components/mediaTypes/Item"}}


def test_openapi_3_2_media_type_reference_in_request_body(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": REFERENCED_CONTENT},
        },
        version="3.2.0",
        components=MEDIA_TYPE_COMPONENTS,
    )

    @run_given(operation.as_strategy(), max_examples=10)
    def test(case):
        assert set(case.body) == {"id"}
        assert isinstance(case.body["id"], int)


def test_openapi_3_2_media_type_reference_in_parameter(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [{"name": "q", "in": "query", "required": True, "content": REFERENCED_CONTENT}],
        },
        version="3.2.0",
        components=MEDIA_TYPE_COMPONENTS,
    )

    @run_given(operation.as_strategy(), max_examples=10)
    def test(case):
        value = json.loads(case.query["q"])
        assert set(value) == {"id"}
        assert isinstance(value["id"], int)


@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
def test_openapi_3_2_unresolvable_media_type_reference_in_request_body(ctx, required):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {
                "required": required,
                "content": {"application/json": {"$ref": "#/components/mediaTypes/Missing"}},
            },
        },
        version="3.2.0",
        components=MEDIA_TYPE_COMPONENTS,
    )
    assert [(skipped.location, skipped.reference, skipped.required) for skipped in operation.skipped_parameters] == [
        ("body", "#/components/mediaTypes/Missing", required)
    ]


def test_openapi_3_2_unresolvable_media_type_reference_in_response(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {"application/json": {"$ref": "#/components/mediaTypes/Missing"}},
                },
                "404": {"description": "Not Found", "content": REFERENCED_CONTENT},
            }
        },
        version="3.2.0",
        components=MEDIA_TYPE_COMPONENTS,
    )
    headers = {"content-type": ["application/json"]}
    operation.validate_response(response_factory.core(content=b'{"id": "bad"}', headers=headers))
    with pytest.raises(JsonSchemaError):
        operation.validate_response(response_factory.core(content=b'{"id": "bad"}', headers=headers, status_code=404))


# Open API 3.0 documents sometimes point a media type at a schema; a boolean one constrains nothing.
def test_media_type_reference_to_boolean_schema(ctx, response_factory):
    content = {"application/json": {"$ref": "#/components/schemas/Any"}}
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": content},
            "responses": {"200": {"description": "OK", "content": content}},
        },
        components={"schemas": {"Any": True}},
    )
    assert [body.media_type for body in operation.body] == ["application/json"]
    operation.validate_response(
        response_factory.core(content=b'{"id": "bad"}', headers={"content-type": ["application/json"]})
    )


@pytest.mark.parametrize(
    "content",
    [REFERENCED_CONTENT, {**REFERENCED_CONTENT, "text/plain": "malformed"}],
    ids=["reference", "reference-next-to-malformed-entry"],
)
def test_openapi_3_2_media_type_reference_in_response(ctx, response_factory, content):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"responses": {"200": {"description": "OK", "content": content}}},
        version="3.2.0",
        components=MEDIA_TYPE_COMPONENTS,
    )
    with pytest.raises(JsonSchemaError):
        operation.validate_response(
            response_factory.core(content=b'{"id": "bad"}', headers={"content-type": ["application/json"]})
        )


def test_openapi_3_2_media_type_reference_into_other_file_in_response(ctx, response_factory):
    ctx.makefile(
        {
            "components": {
                "mediaTypes": {"Item": {"schema": {"$ref": "#/components/schemas/Item"}}},
                "schemas": {"Item": ITEM},
            }
        },
        filename="media",
    )
    content = {"application/json": {"$ref": "media.json#/components/mediaTypes/Item"}}
    path = ctx.openapi.write_schema(
        {"/items": {"get": {"responses": {"200": {"description": "OK", "content": content}}}}}, version="3.2.0"
    )
    operation = schemathesis.openapi.from_path(str(path))["/items"]["GET"]
    headers = {"content-type": ["application/json"]}
    operation.validate_response(response_factory.core(content=b'{"id": 1}', headers=headers))
    with pytest.raises(JsonSchemaError):
        operation.validate_response(response_factory.core(content=b'{"id": "bad"}', headers=headers))


@pytest.mark.parametrize(
    "parameters",
    [
        [
            {"name": "q", "in": "query", "schema": {"type": "string"}},
            {"name": "ignored", "in": "querystring", "content": {"application/json": {"schema": {"type": "object"}}}},
        ],
        [
            {
                "name": "ignored1",
                "in": "querystring",
                "content": {"application/json": {"schema": {"type": "object"}}},
            },
            {
                "name": "ignored2",
                "in": "querystring",
                "content": {"application/json": {"schema": {"type": "object"}}},
            },
        ],
    ],
    ids=["query-and-querystring", "multiple-querystring"],
)
def test_openapi_3_2_querystring_parameter_constraints(ctx, parameters):
    schema = ctx.openapi.load_schema(
        {
            "/search": {
                "get": {
                    "parameters": parameters,
                }
            }
        },
        version="3.2.0",
    )
    with pytest.raises(InvalidSchema, match="Invalid `parameters` definition"):
        schema["/search"]["GET"]


@pytest.mark.parametrize(
    ("version", "invalid_schema", "expected_error"),
    [
        ("3.0.0", {"openapi": "3.0.0"}, '"info" is a required property'),
        ("3.1.0", {"openapi": "3.1.0"}, '"info" is a required property'),
        ("3.2.0", {"openapi": "3.2.0"}, '"info" is a required property'),
    ],
    ids=["openapi-3.0", "openapi-3.1", "openapi-3.2"],
)
def test_validate_rejects_invalid_schema(version, invalid_schema, expected_error):
    with pytest.raises(jsonschema_rs.ValidationError, match=expected_error):
        schemathesis.openapi.from_dict(invalid_schema).validate()


@pytest.mark.parametrize(
    "version",
    ["3.0.0", "3.1.0", "3.2.0"],
    ids=["openapi-3.0", "openapi-3.1", "openapi-3.2"],
)
def test_validate_accepts_valid_schema(version):
    raw_schema = {
        "openapi": version,
        "info": {"title": "Test", "version": "0.1.0"},
        "paths": {},
    }
    schemathesis.openapi.from_dict(raw_schema).validate()


def test_schema_error_on_path(ctx, simple_schema):
    simple_schema["paths"] = {None: "", "/foo": {"post": RESPONSES}}
    schema = ctx.openapi.load_schema(
        simple_schema["paths"],
        version=simple_schema["swagger"],
        info=simple_schema["info"],
        host=simple_schema["host"],
        basePath=simple_schema["basePath"],
        schemes=simple_schema["schemes"],
    )
    operations = list(schema.get_all_operations())
    assert len(operations) == 2
    errors = [op for op in operations if isinstance(op, Err)]
    assert len(errors) == 1
    assert errors[0].err().path == "null"
    assert errors[0].err().method is None
    oks = [op for op in operations if isinstance(op, Ok)]
    assert len(oks) == 1
    assert oks[0].ok().path == "/foo"
    assert oks[0].ok().method == "post"


def test_response_validation_selects_media_type(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/value": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "Success",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["id"],
                                        "properties": {"id": {"type": "integer"}},
                                    }
                                },
                                "application/problem+json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["title"],
                                        "properties": {"title": {"type": "string"}},
                                    }
                                },
                            },
                        }
                    }
                }
            }
        }
    )
    operation = schema["/value"]["GET"]
    request = requests.Request("GET", "http://example.com/value").prepare()

    def make_response(content_type: str, payload: str) -> HTTPResponse:
        return HTTPResponse(
            status_code=200,
            headers={"content-type": [content_type]},
            content=payload.encode(),
            request=request,
            elapsed=0.0,
            verify=False,
        )

    # application/json schema requires "id"
    schema.validate_response(operation, make_response("application/json", '{"id": 1}'))

    # application/problem+json schema requires "title"
    with pytest.raises(JsonSchemaError):
        schema.validate_response(operation, make_response("application/problem+json", '{"id": 1}'))
    schema.validate_response(operation, make_response("application/problem+json", '{"title": "Oops"}'))


@pytest.mark.parametrize(
    ("content_type", "payload", "expect_error"),
    [
        # Exact match to application/json (first schema - requires "id")
        ("application/json", '{"id": 1}', None),
        ("application/json; charset=utf-8", '{"id": 1}', None),
        ("application/json;charset=utf-8", '{"id": 1}', None),
        ("application/json", '{"id": 42}', None),
        ("application/json", '{"wrong": "data"}', JsonSchemaError),
        # Wildcard match to application/* (second schema - requires "data" as string)
        ("application/xml", '{"data": "test"}', None),
        # Exact match to application/vnd.api+json (third schema - requires "data" as array)
        ("application/vnd.api+json", '{"data": []}', None),
        ("application/vnd.api+json", '{"id": 42}', JsonSchemaError),
        # Unmatched content types skip response schema validation
        ("text/plain", '{"id": 1}', None),
        ("image/png", '{"id": 1}', None),
        ("text/html", '{"id": 1}', None),
        # Malformed Content-Type causes deserialization error
        ("invalid", '{"id": 1}', Failure),
        ("application", '{"id": 1}', Failure),
    ],
)
def test_response_validation_media_type_edge_cases(ctx, content_type, payload, expect_error):
    schema = ctx.openapi.load_schema(
        {
            "/value": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "Success",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["id"],
                                        "properties": {"id": {"type": "integer"}},
                                    }
                                },
                                "application/*": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["data"],
                                        "properties": {"data": {"type": "string"}},
                                    }
                                },
                                "application/vnd.api+json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["data"],
                                        "properties": {"data": {"type": "array"}},
                                    }
                                },
                            },
                        }
                    }
                }
            }
        }
    )
    operation = schema["/value"]["GET"]
    request = requests.Request("GET", "http://example.com/value").prepare()

    headers = {"content-type": [content_type]}
    response = HTTPResponse(
        status_code=200,
        headers=headers,
        content=payload.encode(),
        request=request,
        elapsed=0.0,
        verify=False,
    )

    if expect_error:
        with pytest.raises(expect_error):
            schema.validate_response(operation, response)
    else:
        schema.validate_response(operation, response)


RESPONSES = {"responses": {"200": {"description": "OK"}}}
SCHEMA = {
    "openapi": "3.0.2",
    "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
    "paths": {
        "/foo": {"get": {"operationId": "getFoo", **RESPONSES}, "post": {"operationId": "postFoo", **RESPONSES}},
        "/bar": {"get": {"operationId": "getBar", **RESPONSES}, "post": {"operationId": "postBar", **RESPONSES}},
    },
}


@pytest.mark.parametrize(
    ("operation_id", "reference", "path", "method"),
    [
        ("getFoo", "#/paths/~1foo/get", "/foo", "GET"),
        ("postBar", "#/paths/~1bar/post", "/bar", "POST"),
    ],
)
def test_get_operation(ctx, operation_id, reference, path, method):
    schema = ctx.openapi.load_schema(SCHEMA["paths"])
    for getter, key in ((schema.find_operation_by_id, operation_id), (schema.find_operation_by_reference, reference)):
        operation = getter(key)
        assert operation.path == path
        assert operation.method.upper() == method


def test_find_operation_by_path_without_operation_id(ctx):
    schema = ctx.openapi.load_schema({"/users/{user_id}": {"get": RESPONSES}})
    assert schema.find_operation_by_path("GET", "/users/42").label == "GET /users/{user_id}"


def test_find_operation_by_id_in_referenced_path(ctx):
    schema = ctx.openapi.load_schema(
        {"/foo": {"$ref": "#/components/x-paths/Path"}},
        components={
            "x-paths": {
                "Path": {"get": {"operationId": "getFoo", **RESPONSES}},
            },
        },
    )
    operation = schema.find_operation_by_id("getFoo")
    assert operation.path == "/foo"
    assert operation.method.upper() == "GET"


def test_find_operation_by_reference_outside_paths(ctx):
    schema = ctx.openapi.load_schema(
        {"/foo": {"$ref": "#/components/x-paths/Path"}},
        components={"x-paths": {"Path": {"get": {"operationId": "getFoo", **RESPONSES}}}},
    )
    with pytest.raises(OperationNotFound, match="Operation '#/components/x-paths/Path/get' not found"):
        schema.find_operation_by_reference("#/components/x-paths/Path/get")


def test_find_operation_by_id_in_referenced_path_shared_parameters(ctx):
    # The referenced path item has parameters that must merge into the operation.
    parameter = ctx.openapi.parameter("query", "foo", {"type": "string"}, required=None)
    schema = ctx.openapi.load_schema(
        {"/foo": {"$ref": "#/components/x-paths/Path"}},
        components={
            "x-paths": {
                "Path": {
                    "get": {"operationId": "getFoo", **RESPONSES},
                    "parameters": [parameter],
                }
            },
        },
    )
    operation = schema.find_operation_by_id("getFoo")
    assert operation.path == "/foo"
    assert operation.method.upper() == "GET"


def test_find_operation_by_id_no_paths_on_openapi_3_1(ctx):
    schema = ctx.openapi.load_schema(None, version="3.1.0")
    with pytest.raises(OperationNotFound):
        schema.find_operation_by_id("getFoo")


def test_ssl_error(ctx):
    api = ctx.openapi.apps.success()
    with pytest.raises(LoaderError) as exc:
        # Hit the HTTP server over HTTPS to trigger an SSL handshake failure.
        schemathesis.openapi.from_url(f"https://127.0.0.1:{api.port}")
    assert exc.value.message == "SSL verification problem"
    assert exc.value.extras[0].startswith(
        (
            "[SSL: WRONG_VERSION_NUMBER] wrong version number",
            "[SSL] record layer failure",
            "[SSL: RECORD_LAYER_FAILURE] record layer failure",
        )
    )


@pytest.mark.parametrize("charset", ["bogus-xyz", "undefined"])
def test_from_url_survives_bad_charset(ctx, app_runner, charset):
    # A server lying about its charset over a valid UTF-8 JSON body must still load.
    schema_dict = ctx.openapi.build_schema({"/foo": {"get": {}}})
    app = Flask(__name__)

    @app.route("/openapi.json")
    def openapi_spec():
        response = jsonify(schema_dict)
        response.headers["Content-Type"] = f"application/json; charset={charset}"
        return response

    loaded = schemathesis.openapi.from_url(app_runner.openapi_url(app))
    assert loaded.raw_schema == schema_dict


def test_openapi_asgi_loader():
    app = FastAPI()

    @app.get("/users")
    async def users():
        return {"success": True}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    strategy = schema["/users"]["GET"].as_strategy()

    @run_given(strategy, max_examples=1)
    def test(case):
        assert case.call().status_code == 200


def test_openapi_asgi_loader_starts_lifespan():
    # A schema route may only be able to respond once the application has started.
    spec = {
        "openapi": "3.0.2",
        "info": {"title": "t", "version": "1"},
        "paths": {"/users": {"get": {"responses": {"200": {"description": "OK"}}}}},
    }

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    scope["state"]["spec"] = spec
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        body = json.dumps(scope["state"]["spec"]).encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    operations = [result.ok() for result in schema.get_all_operations()]
    assert [f"{operation.method.upper()} {operation.path}" for operation in operations] == ["GET /users"]


def test_openapi_wsgi_loader(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app)
    strategy = schema["/api/success"]["GET"].as_strategy()

    @run_given(strategy, max_examples=1)
    def test(case):
        assert case.call().status_code == 200


def test_openapi_wsgi_loader_plain_application(ctx):
    spec = json.dumps(ctx.openapi.build_schema({"/users": {"get": {}}}))

    def app(environ, start_response):
        start_response("200 OK", [("Content-Type", "application/json")])
        return [spec.encode() if environ["PATH_INFO"] == "/openapi.json" else b'{"success": true}']

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    assert schema["/users"]["GET"].Case().call().json() == {"success": True}


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("4.0.0", "The provided schema uses Open API 4.0.0, which is currently not supported."),
        ("3.1", 'The `openapi` field must be a string, got 3.1. Quote the full version, e.g. `openapi: "3.1.0"`.'),
        ("3", 'The `openapi` field must be a string, got 3. Quote the full version, e.g. `openapi: "3.1.0"`.'),
    ],
    ids=["unsupported", "unquoted-float", "unquoted-int"],
)
def test_unsupported_openapi_version(version, expected):
    with pytest.raises(LoaderError, match=expected):
        schemathesis.openapi.from_file(f"openapi: {version}")


def test_unquoted_swagger_version():
    # Swagger has a single version, so a YAML number is unambiguous and stays accepted.
    schema = schemathesis.openapi.from_file("swagger: 2.0\ninfo: {title: t, version: '1'}")
    assert schema.specification.version == "2.0"
    (result,) = schema.get_all_operations()
    assert '"paths" is a required property' in str(result.err())


def test_number_deserializing(ctx, testdir):
    # Scientific-notation numbers without a dot (via json.dumps) must round-trip through the YAML loader.
    schema = ctx.openapi.build_schema(
        {
            "/teapot": {
                "get": {
                    "summary": "Test",
                    "parameters": [ctx.openapi.parameter("query", "key", {"type": "number", "multipleOf": 0.00001})],
                }
            }
        },
    )

    schema_path = testdir.makefile(".yaml", schema=json.dumps(schema))
    parsed = schemathesis.openapi.from_path(str(schema_path))
    value = parsed.raw_schema["paths"]["/teapot"]["get"]["parameters"][0]["schema"]["multipleOf"]
    assert isinstance(value, float)


def test_from_dict_yaml_aliases_with_non_string_keys(ctx):
    raw_schema = yaml.safe_load("""
openapi: 3.0.2
info: {title: t, version: "1"}
paths:
  /a:
    get:
      parameters: &parameters
        - {name: q, in: query, schema: {type: string}}
      responses: &responses
        200: {description: OK}
  /b:
    get:
      parameters: *parameters
      responses: *responses
""")

    schema = schemathesis.openapi.from_dict(raw_schema)

    assert [schema[p]["GET"].definition.raw for p in ("/a", "/b")] == [
        {
            "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"}, required=None)],
            "responses": {"200": {"description": "OK"}},
        }
    ] * 2


PRICE = Decimal("1.5")


@pytest.mark.parametrize(
    ("price", "media_type", "expected"),
    [
        ({"type": "number", "default": PRICE}, {}, b"1.5"),
        ({"type": "number", "example": PRICE}, {}, b"1.5"),
        ({"type": "number", "examples": [PRICE]}, {}, b"1.5"),
        ({"type": "number", "enum": [PRICE]}, {}, b"1.5"),
        ({"type": "number"}, {"example": {"price": PRICE}}, b"1.5"),
        ({"type": "number"}, {"examples": {"first": {"value": {"price": PRICE}}}}, b"1.5"),
        ({"type": "integer", "enum": [Decimal(10)]}, {}, b"10"),
        ({"type": "integer", "enum": [Decimal("10.0")]}, {}, b"10"),
        ({"type": "integer", "enum": [Decimal(100000000000000000001)]}, {}, b"100000000000000000001"),
        ({"type": "number", "enum": [Decimal("0.12345678901234567890")]}, {}, b"0.12345678901234568"),
    ],
    ids=[
        "default",
        "example",
        "examples",
        "enum",
        "media-type-example",
        "media-type-examples",
        "integer",
        "integer-with-zero-fraction",
        "integer-above-int64",
        "more-digits-than-a-float",
    ],
)
def test_from_dict_decimals_are_sent_as_json_numbers(ctx, price, media_type, expected):
    body = {"type": "object", "properties": {"price": price}, "required": ["price"]}
    paths = {
        "/orders": {
            "post": {"requestBody": {"required": True, "content": {"application/json": {"schema": body, **media_type}}}}
        }
    }
    app = ctx.openapi.make_flask_app(paths)
    app.add_url_rule("/orders", "orders", lambda: "", methods=["POST"])
    api = ctx.openapi.serve(app)
    schema = ctx.openapi.load_schema(paths)
    schema.config.update(base_url=api.base_url)

    stream = EventStream(
        schema,
        phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE, PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE],
        max_examples=10,
    ).execute()

    assert [event.info.format() for event in stream.find_all(events.NonFatalError)] == []
    # Fuzzing can reach the same value on its own, so only what the coverage phase takes from the schema counts.
    assert b'{"price": ' + expected + b"}" in {
        interaction.request.body
        for event in stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
        for interaction in event.recorder.interactions.values()
    }


def add_decimal_to_schema(context, raw_schema):
    content = raw_schema["paths"]["/orders"]["post"]["requestBody"]["content"]
    content["application/json"]["schema"]["properties"]["price"]["enum"] = [PRICE]


def replace_body_before_call(context, case, kwargs):
    case.body = {"price": PRICE}


@pytest.mark.parametrize(
    ("name", "hook"),
    [("before_load_schema", add_decimal_to_schema), ("before_call", replace_body_before_call)],
    ids=["before-load-schema", "before-call"],
)
def test_decimals_added_by_hooks_are_sent_as_json_numbers(ctx, name, hook):
    body = {"type": "object", "properties": {"price": {"type": "number"}}, "required": ["price"]}
    app = ctx.openapi.make_flask_app({"/orders": {"post": {"requestBody": ctx.openapi.request_body(body)}}})
    app.add_url_rule("/orders", "orders", lambda: "", methods=["POST"])
    schemathesis.hook(name)(hook)
    schema = ctx.openapi.load_app_schema(app)

    stream = EventStream(schema, phases=[PhaseName.COVERAGE], modes=[GenerationMode.POSITIVE]).execute()

    assert [event.info.format() for event in stream.find_all(events.NonFatalError)] == []
    assert b'{"price": 1.5}' in {
        interaction.request.body
        for event in stream.find_all(events.ScenarioFinished)
        for interaction in event.recorder.interactions.values()
    }


def test_yaml_values_without_json_type_load_as_their_text(tmp_path):
    # JSON has neither bytes nor dates, so such values stay the text written in the document.
    path = tmp_path / "openapi.yaml"
    path.write_text("""
openapi: 3.0.2
info: {title: t, version: "1"}
paths:
  /items:
    get:
      parameters:
        - {name: q, in: query, schema: {type: string, default: !!binary enp6, enum: [!!binary eA==, plain]}}
        - {name: day, in: query, schema: {type: string}, example: !!timestamp 2024-01-01}
      responses: {"200": {description: OK}}
""")
    schema = schemathesis.openapi.from_path(path)
    assert schema.raw_schema["paths"]["/items"]["get"]["parameters"] == [
        {
            "name": "q",
            "in": "query",
            "schema": {"type": "string", "default": "enp6", "enum": ["eA==", "plain"]},
        },
        {"name": "day", "in": "query", "schema": {"type": "string"}, "example": "2024-01-01"},
    ]


def test_split_file_schema_with_uri_reserved_path_chars(ctx, tmp_path):
    # Split-file OpenAPI layouts mirror path templates; refs like './paths/{id}/op.yaml' must resolve.
    target_dir = tmp_path / "paths" / "{id}"
    target_dir.mkdir(parents=True)
    (target_dir / "op.yaml").write_text(
        yaml.safe_dump(
            {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        )
    )
    root = tmp_path / "openapi.yaml"
    root.write_text(
        yaml.safe_dump(
            {
                "openapi": "3.0.0",
                "info": {"title": "repro", "version": "1.0"},
                "paths": {"/items/{id}": {"$ref": "./paths/{id}/op.yaml"}},
            }
        )
    )

    schema = schemathesis.openapi.from_path(str(root))
    operation = schema["/items/{id}"]["GET"]

    assert operation.label == "GET /items/{id}"
    assert operation.definition.raw["operationId"] == "getItem"
    assert [(p.name, p.location) for p in operation.iter_parameters()] == [("id", "path")]


def test_unsupported_type():
    with pytest.raises(
        LoaderError, match="Unable to determine the Open API version as it's not specified in the document."
    ):
        schemathesis.openapi.from_dict({})


if platform.python_implementation() == "PyPy":
    JSON_ERROR = ["Key name must be string at char: line 1 column 2 (char 1)"]
else:
    JSON_ERROR = ["Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"]
YAML_ERROR = [
    f"unacceptable character #x0080: {'control' if yaml.__with_libyaml__ else 'special'} characters are not allowed",
    '  in "<unicode string>", position 2',
]


@pytest.mark.parametrize(
    ("schema_url", "content_type", "payload", "expected"),
    [
        ("openapi.json", "application/json", b"{1", JSON_ERROR),
        ("openapi.yaml", "text/yaml", b'{"\x80": 1}', YAML_ERROR),
    ],
)
def test_parsing_errors_uri(schema_url, content_type, payload, expected, app_runner):
    app = Flask("test_app")

    @app.route(f"/{schema_url}")
    def schema():
        return Response(payload, content_type=content_type)

    url = app_runner.openapi_url(app, path=f"/{schema_url}")

    with pytest.raises(LoaderError) as exc:
        schemathesis.openapi.from_url(url)
    assert exc.value.extras == expected


def test_unknown_content_type_retry_yaml(app_runner):
    payload = make_schema("simple_openapi.yaml")
    payload = yaml.safe_dump(payload)

    app = Flask("test_app")

    @app.route("/schema")
    def schema():
        return Response(payload, content_type="application/vnd.oai.openapi; charset=utf-8")

    schemathesis.openapi.from_url(app_runner.openapi_url(app, path="/schema"))


def test_malformed_content_type_falls_back_to_parsing(ctx, app_runner):
    raw_schema = ctx.openapi.build_schema({"/x": {"get": {}}})
    app = Flask("test_app")

    @app.route("/openapi.json")
    def schema():
        return Response(json.dumps(raw_schema), content_type="json")

    assert schemathesis.openapi.from_url(app_runner.openapi_url(app)).raw_schema == raw_schema


@pytest.mark.parametrize(
    ("schema_path", "payload", "expected"),
    [
        ("openapi.json", "{1", JSON_ERROR),
        ("openapi.yaml", '{"\x80": 1}', YAML_ERROR),
    ],
)
def test_parsing_errors_path(testdir, schema_path, payload, expected):
    name, ext = schema_path.split(".")
    schema_file = testdir.makefile(f".{ext}", **{name: payload})

    with pytest.raises(LoaderError) as exc:
        schemathesis.openapi.from_path(str(schema_file))

    assert exc.value.extras == expected


@pytest.mark.parametrize(
    "data",
    ['{"openapi": "3.0.0"}', "openapi: 3.0.0"],
)
def test_from_file(data) -> None:
    for input_data in (data, io.StringIO(data)):
        assert schemathesis.openapi.from_file(input_data).raw_schema == {"openapi": "3.0.0"}


@pytest.mark.parametrize(
    "data",
    [
        "{invalid json",
        "invalid: yaml:\nindentation",
        "openapi: 3.0.0\npaths: !!map [1]",
        "openapi: 3.0.0\npaths: {}\n? [a]\n: 1",
        "openapi: 3.0.0\nx-limit: !!int x",
        "openapi: 3.0.0\nx-limit: !!int ''",
        "openapi: 3.0.0\nx-limit: !!float x",
        "openapi: 3.0.0\nx-limit: !!bool x",
        "openapi: 3.0.0\nx-limit: !!timestamp x",
        "openapi: 3.0.0\nx-limit: !!timestamp 2026-13-01",
        "",
        "   \n  \t  ",
    ],
)
def test_from_file_invalid_input(data: str) -> None:
    for input_data in (data, io.StringIO(data)):
        with pytest.raises(LoaderError):
            schemathesis.openapi.from_file(input_data)
