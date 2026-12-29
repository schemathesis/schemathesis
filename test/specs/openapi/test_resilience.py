import json

import pytest

import schemathesis
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.parameters import SkippedParameter
from schemathesis.core.result import Err, Ok
from schemathesis.engine import events
from schemathesis.generation.modes import GenerationMode
from schemathesis.specs.openapi.adapter.responses import ResolvedSchema
from test.utils import EventStream


def _schema(servers):
    return {
        "openapi": "3.0.0",
        "info": {"title": "T", "version": "1"},
        "servers": servers,
        "paths": {"/x": {"get": {"responses": {"200": {"description": "OK"}}}}},
    }


@pytest.mark.parametrize(
    "servers",
    [
        [{}],
        [{"url": None}],
        [{"url": 42}],
        [{"url": "{var}", "variables": None}],
        [{"url": "{var}", "variables": {"var": "x"}}],
        [{"url": "{var}", "variables": {"var": {}}}],
        [None],
        ["http://x"],
        "not-a-list",
        {"url": "http://x"},
        [{"url": "http://x/{undefined}"}],
        [{"url": "http://x/}"}],
        [{"url": "http://x/{"}],
        [{"url": "http://x/{var!}", "variables": {"var": {"default": "v"}}}],
    ],
    ids=[
        "missing_url",
        "url_none",
        "url_non_string",
        "variables_none",
        "variables_string_value",
        "variable_missing_default",
        "server_none",
        "server_string",
        "servers_string",
        "servers_dict",
        "url_undefined_variable",
        "url_stray_closing_brace",
        "url_unclosed_brace",
        "url_bad_conversion",
    ],
)
def test_invalid_servers_v3(servers):
    with pytest.raises(InvalidSchema):
        schema = schemathesis.openapi.from_dict(_schema(servers))
        assert schema.base_path


def _swagger_schema(**overrides):
    base = {
        "swagger": "2.0",
        "info": {"title": "T", "version": "1"},
        "host": "api.example.com",
        "basePath": "/v1",
        "schemes": ["https"],
        "paths": {"/x": {"get": {"responses": {"200": {"description": "OK"}}}}},
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "overrides",
    [
        {"basePath": None},
        {"basePath": 42},
        {"basePath": ["/v1"]},
    ],
    ids=[
        "basePath_none",
        "basePath_int",
        "basePath_list",
    ],
)
def test_invalid_base_path_v2(overrides):
    schema = schemathesis.openapi.from_dict(_swagger_schema(**overrides))
    with pytest.raises(InvalidSchema):
        assert schema.base_path


@pytest.mark.parametrize(
    "overrides",
    [
        {"parameters": None},
        {"parameters": [None]},
        {"parameters": ["not-a-dict"]},
    ],
    ids=[
        "parameters_none",
        "parameter_none",
        "parameter_string",
    ],
)
def test_invalid_parameters_v2(overrides):
    base = _swagger_schema()
    base["paths"]["/x"]["get"].update(overrides)
    schema = schemathesis.openapi.from_dict(base)
    results = list(schema.get_all_operations())
    assert results
    for result in results:
        assert isinstance(result, Err)
        assert isinstance(result.err(), InvalidSchema)


@pytest.mark.parametrize(
    "parameters",
    [None, [None], ["not-a-dict"], [42]],
    ids=["parameters_none", "parameter_none", "parameter_string", "parameter_int"],
)
def test_invalid_parameters_v3(parameters):
    schema = schemathesis.openapi.from_dict(
        {
            "openapi": "3.0.0",
            "info": {"title": "T", "version": "1"},
            "paths": {"/x": {"get": {"parameters": parameters, "responses": {"200": {"description": "OK"}}}}},
        }
    )
    results = list(schema.get_all_operations())
    assert results
    for result in results:
        assert isinstance(result, Err)
        assert isinstance(result.err(), InvalidSchema)


def _first_operation(schema):
    return next(iter(schema.get_all_operations()))


_OK_RESPONSES = {"responses": {"200": {"description": "OK"}}}


@pytest.mark.parametrize("version", ["2.0", "3.0.2"], ids=["v2", "v3"])
@pytest.mark.parametrize("definition", [None, "not-an-object"], ids=["none", "string"])
def test_malformed_operation_node(ctx, version, definition):
    schema = ctx.openapi.load_schema({"/things": {"post": definition}, "/ok": {"get": _OK_RESPONSES}}, version=version)
    results = list(schema.get_all_operations())
    assert isinstance(results[0], Err)
    assert isinstance(results[0].err(), InvalidSchema)
    assert "Location:\n    paths -> /things -> post" in str(results[0].err())
    assert schema.statistic.operations.total == len(results)


@pytest.mark.parametrize("version", ["2.0", "3.0.2"], ids=["v2", "v3"])
@pytest.mark.parametrize("responses", [None, "not-an-object", 42], ids=["none", "string", "integer"])
def test_malformed_responses_node(ctx, version, responses):
    schema = ctx.openapi.load_schema(
        {"/things": {"post": {"responses": responses}}, "/ok": {"get": _OK_RESPONSES}}, version=version
    )
    results = list(schema.get_all_operations())
    assert isinstance(results[0], Err)
    assert isinstance(results[0].err(), InvalidSchema)
    assert schema.statistic.operations.total == len(results)


@pytest.mark.parametrize("version", ["2.0", "3.0.2"], ids=["v2", "v3"])
@pytest.mark.parametrize(
    "path_item",
    [{"post": None}, {"post": "not-an-object"}, {"$ref": "#/x-missing"}, {"$ref": "missing.yaml"}],
    ids=["none", "string", "missing-pointer", "missing-file"],
)
def test_operation_lookup_survives_malformed_sibling(ctx, version, path_item):
    schema = ctx.openapi.load_schema(
        {"/things": path_item, "/ok": {"get": {"operationId": "ok", **_OK_RESPONSES}}},
        version=version,
    )
    assert schema.find_operation_by_id("ok").label == "GET /ok"


@pytest.mark.parametrize("body_schema", [True, False], ids=["true", "false"])
def test_boolean_body_schema_v2(ctx, body_schema):
    schema = ctx.openapi.load_schema(
        {
            "/things": {
                "post": {
                    "parameters": [ctx.openapi.parameter("body", "body", body_schema)],
                    **_OK_RESPONSES,
                }
            }
        },
        version="2.0",
    )
    results = list(schema.get_all_operations())
    assert isinstance(results[0], Ok)
    assert schema.statistic.operations.total == len(results)


@pytest.mark.parametrize(
    "request_body",
    ["not-an-object", {"content": None}, {"content": "not-an-object"}, {"content": {"application/json": None}}],
    ids=["request_body_string", "content_none", "content_string", "media_type_none"],
)
def test_malformed_request_body_node_v3(ctx, request_body):
    schema = ctx.openapi.load_schema({"/things": {"post": {"requestBody": request_body, **_OK_RESPONSES}}})
    result = _first_operation(schema)
    assert isinstance(result, Err)
    assert isinstance(result.err(), InvalidSchema)
    assert "Location:\n    paths -> /things -> post -> requestBody" in str(result.err())


_BODY_V2 = {"parameters": [{"name": "body", "in": "body", "schema": {"type": "object"}}], **_OK_RESPONSES}


@pytest.mark.parametrize(
    ("version", "operation", "extra", "error"),
    [
        (
            "3.0.2",
            {"parameters": [{"name": "q", "in": "query", "content": []}], **_OK_RESPONSES},
            {},
            "Location:\n    paths -> /things -> post -> parameters",
        ),
        (
            "3.0.2",
            {"parameters": [{"$ref": "parameters.json#/Broken"}], **_OK_RESPONSES},
            {},
            "`content` for query parameter `q` must be an object",
        ),
        ("2.0", {"consumes": 5, **_BODY_V2}, {}, "Location:\n    paths -> /things -> post -> consumes"),
        ("2.0", {"consumes": True, **_BODY_V2}, {}, "Location:\n    paths -> /things -> post -> consumes"),
        ("2.0", {"consumes": [None], **_BODY_V2}, {}, "Location:\n    paths -> /things -> post -> consumes"),
        ("2.0", {"consumes": [[5]], **_BODY_V2}, {}, "Location:\n    paths -> /things -> post -> consumes"),
        ("2.0", _BODY_V2, {"consumes": [None]}, "Location:\n    consumes"),
        ("3.0.2", None, {}, "Location:\n    paths -> /things -> post"),
    ],
    ids=[
        "parameter-content",
        "referenced-parameter-content",
        "consumes-number",
        "consumes-boolean",
        "consumes-null-item",
        "consumes-nested-list",
        "global-consumes-null-item",
        "operation",
    ],
)
def test_malformed_operation_does_not_stop_the_run(ctx, tmp_path, version, operation, extra, error):
    (tmp_path / "parameters.json").write_text(json.dumps({"Broken": {"name": "q", "in": "query", "content": []}}))
    api = ctx.openapi.apps.success()
    raw_schema = ctx.openapi.build_schema(
        {"/things": {"post": operation}, "/api/success": {"get": _OK_RESPONSES}}, version=version, **extra
    )
    (tmp_path / "openapi.json").write_text(json.dumps(raw_schema))
    schema = schemathesis.openapi.from_path(tmp_path / "openapi.json")
    schema.config.update(base_url=api.base_url)

    stream = EventStream(schema, max_examples=1).execute()

    assert stream.find(events.FatalError) is None
    errors = stream.find_all(events.NonFatalError)
    assert {event.label for event in errors} == {"POST /things"}
    assert all(isinstance(event.value, InvalidSchema) and error in str(event.value) for event in errors)
    assert {request.path for request in api.requests} >= {"/api/success"}
    assert stream.find(events.EngineFinished) is not None


@pytest.mark.parametrize("operation_id", [[5], 5], ids=["list", "number"])
def test_non_string_operation_id_is_ignored(ctx, operation_id):
    api = ctx.openapi.apps.success()
    raw_schema = ctx.openapi.build_schema(
        {"/api/success": {"get": {"operationId": operation_id, **_OK_RESPONSES}}, "/ok": {"get": _OK_RESPONSES}}
    )
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.update(base_url=api.base_url)

    stream = EventStream(schema, max_examples=1).execute()

    assert stream.find_all((events.FatalError, events.NonFatalError)) == []
    assert {request.path for request in api.requests} >= {"/api/success", "/ok"}


_FIXED_BODY = {"type": "object", "enum": [{"id": 1}]}
_REQUEST_BODY = {"required": True, "content": {"application/json": {"schema": _FIXED_BODY}}}
_BODY_API_KEY = {"api_key": {"type": "apiKey", "name": "token", "in": "body"}}


@pytest.mark.parametrize(
    ("version", "operation", "extra"),
    [
        (
            "3.0.2",
            {"parameters": [{"name": "payload", "in": "body", "schema": {}}], "requestBody": _REQUEST_BODY},
            {},
        ),
        (
            "3.0.2",
            {"security": [{"api_key": []}], "requestBody": _REQUEST_BODY},
            {"components": {"securitySchemes": _BODY_API_KEY}},
        ),
        (
            "2.0",
            {
                "security": [{"api_key": []}],
                "parameters": [{"name": "payload", "in": "body", "required": True, "schema": _FIXED_BODY}],
            },
            {"securityDefinitions": _BODY_API_KEY},
        ),
    ],
    ids=["v3-parameter", "v3-api-key", "v2-api-key"],
)
def test_invalid_body_location_is_ignored(ctx, version, operation, extra):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {"/things": {"post": {**operation, **_OK_RESPONSES}}, "/api/success": {"get": _OK_RESPONSES}},
        version=version,
        **extra,
    )
    schema.config.update(base_url=api.base_url)

    stream = EventStream(schema, max_examples=1, modes=[GenerationMode.POSITIVE]).execute()

    assert stream.find_all((events.FatalError, events.NonFatalError)) == []
    assert {request.path for request in api.requests} >= {"/api/success", "/things"}
    assert all(request.json() == {"id": 1} for request in api.requests if request.path == "/things")


@pytest.mark.parametrize("security", [{"api_key": []}, "api_key"], ids=["mapping", "string"])
def test_non_list_security_requirements_v3(ctx, security):
    schema = ctx.openapi.load_schema(
        {"/things": {"post": _OK_RESPONSES}},
        security=security,
        components={"securitySchemes": {"api_key": {"type": "apiKey", "name": "k", "in": "header"}}},
    )
    result = _first_operation(schema)
    assert isinstance(result, Err)
    assert isinstance(result.err(), InvalidSchema)
    assert "Location:\n    security" in str(result.err())


@pytest.mark.parametrize(
    "components",
    ["oops", 42, {"securitySchemes": "oops"}],
    ids=["string", "integer", "security_schemes_string"],
)
def test_malformed_components_node_v3(ctx, components):
    result = _first_operation(ctx.openapi.load_schema({"/things": {"post": _OK_RESPONSES}}, components=components))
    assert isinstance(result, Err)
    assert isinstance(result.err(), InvalidSchema)
    assert "Location:\n    components" in str(result.err())


@pytest.mark.parametrize(
    "definitions", ["oops", 42, ["oops"], {"api_key": "oops"}], ids=["string", "integer", "list", "string_scheme"]
)
def test_malformed_security_definitions_without_requirements_v2(ctx, definitions):
    schema = ctx.openapi.load_schema(
        {"/things": {"post": _OK_RESPONSES}}, version="2.0", securityDefinitions=definitions
    )
    assert isinstance(_first_operation(schema), Ok)


@pytest.mark.parametrize("version", ["2.0", "3.0.2"], ids=["v2", "v3"])
@pytest.mark.parametrize("parameters", [{"a": 1}, "not-a-list", 42], ids=["mapping", "string", "integer"])
def test_malformed_path_item_parameters(ctx, version, parameters):
    schema = ctx.openapi.load_schema(
        {"/things": {"parameters": parameters, "post": _OK_RESPONSES}, "/ok": {"get": _OK_RESPONSES}},
        version=version,
    )
    broken, valid = list(schema.get_all_operations())
    assert isinstance(broken, Err)
    assert isinstance(broken.err(), InvalidSchema)
    assert "Location:\n    paths -> /things -> parameters" in str(broken.err())
    assert isinstance(valid, Ok)


@pytest.mark.parametrize(
    ("operation", "components", "location"),
    [
        (
            {"requestBody": {"$ref": "#/components/requestBodies/Broken"}, **_OK_RESPONSES},
            {"requestBodies": {"Broken": "not-an-object"}},
            "components -> requestBodies -> Broken",
        ),
        (
            {"parameters": [{"$ref": "#/components/parameters/Broken"}], **_OK_RESPONSES},
            {"parameters": {"Broken": "not-an-object"}},
            "components -> parameters -> Broken",
        ),
        (
            {"responses": {"200": {"$ref": "#/components/responses/Broken"}}},
            {"responses": {"Broken": "not-an-object"}},
            "components -> responses -> Broken",
        ),
    ],
    ids=["request_body", "parameter", "response"],
)
def test_reference_to_non_object_node_v3(ctx, operation, components, location):
    schema = ctx.openapi.load_schema(
        {"/things": {"post": operation}, "/ok": {"get": _OK_RESPONSES}}, components=components
    )
    broken, valid = list(schema.get_all_operations())
    assert isinstance(broken, Err)
    assert isinstance(broken.err(), InvalidSchema)
    assert f"Location:\n    {location}" in str(broken.err())
    assert isinstance(valid, Ok)


NON_STRING_REFERENCE = {"$ref": 5}


@pytest.mark.parametrize(
    ("path_item", "loads", "total"),
    [
        (NON_STRING_REFERENCE, False, 1),
        ({"post": {"parameters": [NON_STRING_REFERENCE], **_OK_RESPONSES}}, False, 2),
        ({"post": {"requestBody": NON_STRING_REFERENCE, **_OK_RESPONSES}}, False, 2),
        (
            {
                "post": {
                    "requestBody": {"required": True, "content": {"application/json": NON_STRING_REFERENCE}},
                    **_OK_RESPONSES,
                }
            },
            False,
            2,
        ),
        (
            {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": NON_STRING_REFERENCE}},
                    },
                    **_OK_RESPONSES,
                }
            },
            True,
            2,
        ),
        (
            {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "array", "items": NON_STRING_REFERENCE}}},
                    },
                    **_OK_RESPONSES,
                }
            },
            True,
            2,
        ),
        ({"post": {"responses": {"200": NON_STRING_REFERENCE}}}, False, 2),
        (
            {
                "post": {
                    "responses": {"200": {"description": "OK", "content": {"application/json": NON_STRING_REFERENCE}}}
                }
            },
            True,
            2,
        ),
    ],
    ids=[
        "path-item",
        "parameter",
        "request-body",
        "request-body-media-type",
        "request-body-schema",
        "request-body-items-schema",
        "response",
        "response-media-type",
    ],
)
def test_non_string_reference_v3(ctx, path_item, loads, total):
    schema = ctx.openapi.load_schema({"/things": path_item, "/ok": {"get": _OK_RESPONSES}})
    broken, valid = list(schema.get_all_operations())
    if loads:
        assert isinstance(broken, Ok)
    else:
        assert isinstance(broken, Err)
        assert isinstance(broken.err(), InvalidSchema)
    assert isinstance(valid, Ok)
    assert schema.statistic.operations.total == total


def test_non_string_response_schema_reference_v3(ctx):
    operation = ctx.openapi.load_operation(
        "GET /things",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {"application/json": {"schema": NON_STRING_REFERENCE, "example": {"id": 1}}},
                }
            }
        },
    )
    assert list(operation.responses.iter_examples()) == [("200/application/json", {"id": 1})]


@pytest.mark.parametrize("content", [None, {"application/json": None}], ids=["content", "media-type"])
def test_non_object_response_content_v3(ctx, content):
    schema = ctx.openapi.load_schema(
        {"/things": {"get": {"responses": {"200": {"description": "OK", "content": content}}}}}
    )
    assert schema.statistic.operations.total == 1
    assert list(schema["/things"]["GET"].responses.iter_examples()) == []


@pytest.mark.parametrize("required", [None, False, True], ids=["unspecified", "optional", "required"])
def test_body_parameter_with_unresolvable_ref_v2(ctx, required):
    body = ctx.openapi.parameter("body", "payload", {"$ref": "#/definitions/Missing"}, required=None)
    if required is not None:
        body["required"] = required
    schema = ctx.openapi.load_schema(
        {
            "/things": {
                "get": {
                    "parameters": [body, {"name": "page", "in": "query", "type": "integer"}],
                }
            }
        },
        version="2.0",
    )
    result = _first_operation(schema)
    assert isinstance(result, Ok)
    assert list(result.ok().body) == []
    assert [parameter.name for parameter in result.ok().query] == ["page"]
    assert result.ok().skipped_parameters == [
        SkippedParameter(location="body", name="payload", reference="#/definitions/Missing", required=bool(required))
    ]


@pytest.mark.parametrize("reference", ["missing.json", "missing\x00.json"], ids=["missing_file", "null_byte"])
def test_parameter_ref_that_names_no_file_v3(ctx, reference):
    # A reference is arbitrary text, and text with a null byte in it reaches the filesystem as a path.
    schema = ctx.openapi.load_schema(
        {
            "/things": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"$ref": reference})],
                }
            }
        }
    )
    result = _first_operation(schema)
    assert isinstance(result, Err)
    assert "Unresolvable reference" in str(result.err())


@pytest.mark.parametrize("required", [None, False, True], ids=["unspecified", "optional", "required"])
def test_query_parameter_with_unresolvable_ref_v3(ctx, required):
    parameter = ctx.openapi.parameter("query", "filter", {"$ref": "#/components/schemas/Missing"}, required=None)
    if required is not None:
        parameter["required"] = required
    schema = ctx.openapi.load_schema(
        {
            "/things": {
                "get": {
                    "parameters": [
                        parameter,
                        ctx.openapi.parameter("query", "page", {"type": "integer"}, required=None),
                    ],
                }
            }
        }
    )
    result = _first_operation(schema)
    if required:
        assert isinstance(result, Err)
        assert isinstance(result.err(), InvalidSchema)
    else:
        assert isinstance(result, Ok)
        assert [parameter.name for parameter in result.ok().query] == ["page"]


@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
def test_request_body_with_unresolvable_ref_v3(ctx, required):
    schema = ctx.openapi.load_schema(
        {
            "/things": {
                "post": {
                    "requestBody": {
                        "required": required,
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Missing"}},
                            "application/xml": {"schema": {"type": "object"}},
                        },
                    },
                }
            }
        }
    )
    result = _first_operation(schema)
    assert isinstance(result, Ok)
    assert [body.media_type for body in result.ok().body] == ["application/xml"]
    assert result.ok().skipped_parameters == [
        SkippedParameter(location="body", name=None, reference="#/components/schemas/Missing", required=required)
    ]


# The dangling `$ref` sits three levels down in an otherwise usable object; bundling is all-or-nothing.
def test_nested_unresolvable_ref_in_optional_parameter_v3(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/things": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter(
                            "query",
                            "filter",
                            {
                                "type": "object",
                                "properties": {"nested": {"items": {"$ref": "#/components/schemas/Missing"}}},
                            },
                            required=False,
                        )
                    ],
                }
            }
        }
    )
    result = _first_operation(schema)
    assert isinstance(result, Ok)
    assert list(result.ok().query) == []


# `required` and the parameter's name live behind the `$ref`, not on the stub that names it.
@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
def test_referenced_parameter_with_unresolvable_ref_v3(ctx, required):
    schema = ctx.openapi.load_schema(
        {
            "/things": {
                "get": {
                    "parameters": [{"$ref": "#/components/parameters/Filter"}],
                }
            }
        },
        components={
            "parameters": {
                "Filter": ctx.openapi.parameter(
                    "query", "filter", {"$ref": "#/components/schemas/Missing"}, required=required
                )
            }
        },
    )
    result = _first_operation(schema)
    if required:
        assert isinstance(result, Err)
        assert isinstance(result.err(), InvalidSchema)
    else:
        assert isinstance(result, Ok)
        assert result.ok().skipped_parameters == [
            SkippedParameter(location="query", name="filter", reference="#/components/schemas/Missing")
        ]


def test_response_schema_with_unresolvable_ref_is_unvalidatable(ctx):
    operation = ctx.openapi.load_operation(
        "GET /things",
        {
            "responses": {
                "200": ctx.openapi.response({"type": "object"}),
                "404": ctx.openapi.response(
                    {"$ref": "#/components/schemas/Missing"}, description="Not Found", media_type="*/*"
                ),
            }
        },
    )
    responses = operation.responses

    assert responses.get("200").get_schema("application/json") == ResolvedSchema(
        schema={"type": "object"}, media_type="application/json", name_to_uri={}, unresolvable_reference=None
    )
    assert responses.get("404").get_schema("application/json") == ResolvedSchema(
        schema=None, media_type="*/*", name_to_uri={}, unresolvable_reference="#/components/schemas/Missing"
    )


def test_response_header_with_unresolvable_ref_is_unvalidatable(ctx):
    operation = ctx.openapi.load_operation(
        "GET /things",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {"X-Total": {"schema": {"$ref": "#/components/schemas/Missing"}}},
                }
            }
        },
    )
    header = dict(operation.responses.get("200").headers.items())["X-Total"]

    assert header.unresolvable_reference == "#/components/schemas/Missing"
    assert header.schema == {}
