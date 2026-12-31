import json
from email.message import EmailMessage
from functools import partial
from urllib.parse import unquote, urlsplit

import pytest
import requests
from flask import jsonify, request
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import schemathesis
from schemathesis.core import SCHEMATHESIS_TEST_CASE_HEADER
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.modes import GenerationMode
from schemathesis.specs.openapi.examples import get_strategies_from_examples
from schemathesis.specs.openapi.serialization import (
    _schema_has_nested_object_properties,
    comma_delimited_object,
    conversion,
    deep_object,
    delimited_array,
    delimited_encoded_array,
    delimited_nested_array,
    delimited_object,
    extracted_object,
    label_array,
    label_object,
    label_primitive,
    matrix_array,
    matrix_object,
    matrix_primitive,
    nested_object,
    serialize_openapi3_parameters,
    serialize_swagger2_parameters,
    simple_object,
)
from schemathesis.transport.prepare import get_default_headers
from test.utils import assert_requests_call, run_given

# A branch keeps the parameter's type unknown until the value exists.
_BRANCHING_SCHEMA = {
    "oneOf": [
        {"type": "integer"},
        {"type": "object", "properties": {"number": {"type": "integer"}, "size": {"type": "integer"}}},
    ]
}
PRIMITIVE_SCHEMA = {"type": "integer", "enum": [1]}
NULLABLE_PRIMITIVE_SCHEMA = {"type": "integer", "enum": [1], "nullable": True}
ARRAY_SCHEMA = {"type": "array", "enum": [["blue", "black", "brown"]], "example": ["blue", "black", "brown"]}
NULLABLE_ARRAY_SCHEMA = {"type": "array", "enum": [["blue", "black", "brown"]], "nullable": True}
OBJECT_SCHEMA = {
    "additionalProperties": False,
    "type": "object",
    "properties": {
        "r": {"type": "string", "enum": ["100"], "example": "100"},  # "const" is not supported by Open API
        "g": {"type": "string", "enum": ["200"], "example": "200"},
        "b": {"type": "string", "enum": ["150"], "example": "150"},
    },
    "required": ["r", "g", "b"],
}
NULLABLE_OBJECT_SCHEMA = {
    "additionalProperties": False,
    "type": "object",
    "properties": {
        "r": {"type": "string", "enum": ["100"]},  # "const" is not supported by Open API
        "g": {"type": "string", "enum": ["200"]},
        "b": {"type": "string", "enum": ["150"]},
    },
    "required": ["r", "g", "b"],
    "nullable": True,
}


def chunks(items, n):
    for i in range(0, len(items), n):
        yield items[i : i + n]


# Helpers to avoid dictionary ordering issues


class Prefixed:
    def __init__(self, instance, prefix=""):
        self.instance = instance
        self.prefix = prefix

    def prepare(self, value):
        raise NotImplementedError

    def __eq__(self, other):
        if self.prefix:
            if not other.startswith(self.prefix):
                return False
            prefix_length = len(self.prefix)
            instance = self.instance[prefix_length:]
            other = other[prefix_length:]
        else:
            instance = self.instance
        return self.prepare(instance) == self.prepare(other)

    def __str__(self):
        return self.instance

    def __repr__(self):
        return f"{self.__class__.__name__}('{self.instance}', '{self.prefix}')"


class CommaDelimitedObject(Prefixed):
    def prepare(self, value):
        if not value:
            return {}
        items = unquote(value).split(",")
        return dict(chunks(items, 2))


class DelimitedObject(Prefixed):
    def __init__(self, *args, delimiter=",", **kwargs):
        super().__init__(*args, **kwargs)
        self.delimiter = delimiter

    def prepare(self, value):
        items = unquote(value).split(self.delimiter)
        return dict(item.split("=") for item in items)


def make_openapi_schema(*parameters, version="3.0.2"):
    return {
        "openapi": version,
        "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
        "paths": {
            "/teapot": {
                "get": {"summary": "Test", "parameters": list(parameters), "responses": {"200": {"description": "OK"}}}
            }
        },
    }


def assert_generates(ctx, raw_schema, expected, parameter):
    operation = ctx.openapi.from_full_schema(raw_schema)["/teapot"]["GET"]
    attribute = "path_parameters" if parameter == "path" else parameter

    for strategy in [operation.as_strategy(), *get_strategies_from_examples(operation)]:

        @run_given(case=strategy, max_examples=10)
        def test(case):
            assert getattr(case, attribute) in expected


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "explode", "style", "expected"),
    [
        # Based on examples from https://swagger.io/docs/specification/serialization/
        (OBJECT_SCHEMA, True, "deepObject", {"color[r]": "100", "color[g]": "200", "color[b]": "150"}),
        (OBJECT_SCHEMA, True, "form", {"r": "100", "g": "200", "b": "150"}),
        (OBJECT_SCHEMA, False, "form", {"color": CommaDelimitedObject("r,100,g,200,b,150")}),
        (ARRAY_SCHEMA, False, "pipeDelimited", {"color": "blue|black|brown"}),
        (ARRAY_SCHEMA, True, "pipeDelimited", {"color": ["blue", "black", "brown"]}),
        (ARRAY_SCHEMA, False, "spaceDelimited", {"color": "blue black brown"}),
        (ARRAY_SCHEMA, True, "spaceDelimited", {"color": ["blue", "black", "brown"]}),
        (ARRAY_SCHEMA, False, "form", {"color": "blue,black,brown"}),
        (ARRAY_SCHEMA, True, "form", {"color": ["blue", "black", "brown"]}),
    ],
)
def test_query_serialization_styles_openapi3(ctx, schema, explode, style, expected):
    raw_schema = make_openapi_schema(
        {"name": "color", "in": "query", "required": True, "schema": schema, "explode": explode, "style": style}
    )
    assert_generates(ctx, raw_schema, (expected,), "query")


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (OBJECT_SCHEMA, {"r": "100", "g": "200", "b": "150"}),
        (ARRAY_SCHEMA, {"color": ["blue", "black", "brown"]}),
    ],
)
def test_query_serialization_default_style_explode(ctx, schema, expected):
    raw_schema = make_openapi_schema(ctx.openapi.parameter("query", "color", schema))
    assert_generates(ctx, raw_schema, (expected,), "query")


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (OBJECT_SCHEMA, {"r": "100", "g": "200", "b": "150"}),
        (ARRAY_SCHEMA, {"color": ["blue", "black", "brown"]}),
    ],
)
def test_query_serialization_default_style_explode_via_ref(ctx, schema, expected):
    raw_schema = ctx.openapi.build_schema(
        {
            "/teapot": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "color", {"$ref": "#/components/schemas/Color"})],
                }
            }
        },
        components={"schemas": {"Color": schema}},
    )
    assert_generates(ctx, raw_schema, (expected,), "query")


REFERENCED_POINT = {
    "$ref": "#/components/schemas/Described",
    "type": "object",
    "properties": {"x": {"const": 1}},
    "required": ["x"],
    "additionalProperties": False,
}


# References stay in place when their target has references inside.
@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "style", "expected"),
    [
        ({"$ref": "#/components/schemas/Colors", "type": "array"}, "pipeDelimited", {"q": "blue"}),
        ({"$ref": "#/components/schemas/PointBranch"}, "form", {"x": 1}),
        ({"$ref": "#/components/schemas/PointProperty"}, "form", {"q[point][x]": 1}),
    ],
    ids=["array-type", "object-branch", "nested-object-property"],
)
def test_query_serialization_with_keywords_next_to_reference(ctx, schema, style, expected):
    parameter = {"name": "q", "in": "query", "required": True, "schema": schema, "style": style}
    if style == "pipeDelimited":
        parameter["explode"] = False
    raw_schema = make_openapi_schema(parameter, version="3.1.0")
    raw_schema["components"] = {
        "schemas": {
            "Colors": {"contains": {"$ref": "#/components/schemas/Color"}, "minItems": 1, "maxItems": 1},
            "Color": {"const": "blue"},
            "Described": {"not": {"$ref": "#/components/schemas/Color"}},
            "PointBranch": {"anyOf": [REFERENCED_POINT]},
            "PointProperty": {
                "type": "object",
                "properties": {"point": REFERENCED_POINT},
                "required": ["point"],
                "additionalProperties": False,
            },
        }
    }
    assert_generates(ctx, raw_schema, (expected,), "query")


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "explode", "expected"),
    [
        (ARRAY_SCHEMA, True, {"X-Api-Key": "blue,black,brown"}),
        (ARRAY_SCHEMA, False, {"X-Api-Key": "blue,black,brown"}),
        (OBJECT_SCHEMA, True, {"X-Api-Key": DelimitedObject("r=100,g=200,b=150")}),
        (OBJECT_SCHEMA, False, {"X-Api-Key": CommaDelimitedObject("r,100,g,200,b,150")}),
    ],
)
def test_header_serialization_styles_openapi3(ctx, schema, explode, expected):
    raw_schema = make_openapi_schema(
        {"name": "X-Api-Key", "in": "header", "required": True, "schema": schema, "explode": explode}
    )
    assert_generates(ctx, raw_schema, (expected,), "headers")


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "style", "explode", "expected"),
    [
        (ARRAY_SCHEMA, None, True, {"SessionID": "blue,black,brown"}),
        (ARRAY_SCHEMA, None, False, {"SessionID": "blue,black,brown"}),
        (OBJECT_SCHEMA, None, True, {"SessionID": DelimitedObject("r=100,g=200,b=150")}),
        (OBJECT_SCHEMA, None, False, {"SessionID": CommaDelimitedObject("r,100,g,200,b,150")}),
        (ARRAY_SCHEMA, "cookie", True, {"SessionID": "blue; SessionID=black; SessionID=brown"}),
        (ARRAY_SCHEMA, "cookie", False, {"SessionID": "blue,black,brown"}),
        (OBJECT_SCHEMA, "cookie", True, {"r": "100", "g": "200", "b": "150"}),
        (OBJECT_SCHEMA, "cookie", False, {"SessionID": CommaDelimitedObject("r,100,g,200,b,150")}),
        (OBJECT_SCHEMA, "cookie", None, {"r": "100", "g": "200", "b": "150"}),
    ],
    ids=[
        "form-array-explode",
        "form-array-no-explode",
        "form-object-explode",
        "form-object-no-explode",
        "cookie-array-explode",
        "cookie-array-no-explode",
        "cookie-object-explode",
        "cookie-object-no-explode",
        "cookie-object-default-explode",
    ],
)
def test_cookie_serialization_styles_openapi3(ctx, schema, style, explode, expected):
    parameter = ctx.openapi.parameter("cookie", "SessionID", schema)
    if style is not None:
        parameter["style"] = style
    if explode is not None:
        parameter["explode"] = explode
    raw_schema = make_openapi_schema(parameter, version="3.2.0")
    assert_generates(ctx, raw_schema, (expected,), "cookies")


def test_cookie_style_exploded_object_reaches_wire(ctx, case_factory, app_runner):
    app = ctx.openapi.make_flask_app(
        {
            "/teapot": {
                "get": {
                    "parameters": [
                        {
                            "name": "prefs",
                            "in": "cookie",
                            "required": True,
                            "style": "cookie",
                            "explode": True,
                            "schema": {
                                "type": "object",
                                "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
                                "required": ["a", "b"],
                            },
                        }
                    ],
                }
            }
        },
        version="3.2.0",
    )
    received = []

    @app.route("/teapot")
    def teapot():
        received.append(request.headers.get("Cookie"))
        return ""

    operation = ctx.openapi.from_full_schema(app.config["spec"])["/teapot"]["GET"]
    case_factory(operation=operation, cookies={"prefs": {"a": "x", "b": 1}}).call(
        base_url=app_runner.openapi_url(app, path="")
    )

    assert received == ["a=x; b=1"]


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "style", "explode", "expected"),
    [
        (ARRAY_SCHEMA, "simple", False, {"color": "blue,black,brown"}),
        (NULLABLE_ARRAY_SCHEMA, "simple", False, {"color": "blue,black,brown"}),
        (ARRAY_SCHEMA, "simple", True, {"color": "blue,black,brown"}),
        (NULLABLE_ARRAY_SCHEMA, "simple", True, {"color": "blue,black,brown"}),
        (OBJECT_SCHEMA, "simple", False, {"color": CommaDelimitedObject("r,100,g,200,b,150")}),
        (NULLABLE_OBJECT_SCHEMA, "simple", False, {"color": CommaDelimitedObject("r,100,g,200,b,150")}),
        (OBJECT_SCHEMA, "simple", True, {"color": DelimitedObject("r=100,g=200,b=150")}),
        (NULLABLE_OBJECT_SCHEMA, "simple", True, {"color": DelimitedObject("r=100,g=200,b=150")}),
        (PRIMITIVE_SCHEMA, "label", False, {"color": ".1"}),
        (NULLABLE_PRIMITIVE_SCHEMA, "label", False, {"color": ".1"}),
        (PRIMITIVE_SCHEMA, "label", True, {"color": ".1"}),
        (NULLABLE_PRIMITIVE_SCHEMA, "label", True, {"color": ".1"}),
        (ARRAY_SCHEMA, "label", False, {"color": ".blue,black,brown"}),
        (NULLABLE_ARRAY_SCHEMA, "label", False, {"color": ".blue,black,brown"}),
        (ARRAY_SCHEMA, "label", True, {"color": ".blue.black.brown"}),
        (NULLABLE_ARRAY_SCHEMA, "label", True, {"color": ".blue.black.brown"}),
        (OBJECT_SCHEMA, "label", False, {"color": CommaDelimitedObject(".r,100,g,200,b,150", prefix=".")}),
        (NULLABLE_OBJECT_SCHEMA, "label", False, {"color": CommaDelimitedObject(".r,100,g,200,b,150", prefix=".")}),
        (OBJECT_SCHEMA, "label", True, {"color": DelimitedObject(".r=100.g=200.b=150", prefix=".", delimiter=".")}),
        (
            NULLABLE_OBJECT_SCHEMA,
            "label",
            True,
            {"color": DelimitedObject(".r=100.g=200.b=150", prefix=".", delimiter=".")},
        ),
        (PRIMITIVE_SCHEMA, "matrix", False, {"color": ";color=1"}),
        (NULLABLE_PRIMITIVE_SCHEMA, "matrix", False, {"color": ";color=1"}),
        (PRIMITIVE_SCHEMA, "matrix", True, {"color": ";color=1"}),
        (NULLABLE_PRIMITIVE_SCHEMA, "matrix", True, {"color": ";color=1"}),
        (ARRAY_SCHEMA, "matrix", False, {"color": ";color=blue,black,brown"}),
        (NULLABLE_ARRAY_SCHEMA, "matrix", False, {"color": ";color=blue,black,brown"}),
        (ARRAY_SCHEMA, "matrix", True, {"color": ";color=blue;color=black;color=brown"}),
        (NULLABLE_ARRAY_SCHEMA, "matrix", True, {"color": ";color=blue;color=black;color=brown"}),
        (OBJECT_SCHEMA, "matrix", False, {"color": CommaDelimitedObject(";color=r,100,g,200,b,150", prefix=";color=")}),
        (
            NULLABLE_OBJECT_SCHEMA,
            "matrix",
            False,
            {"color": CommaDelimitedObject(";color=r,100,g,200,b,150", prefix=";color=")},
        ),
        (OBJECT_SCHEMA, "matrix", True, {"color": DelimitedObject(";r=100;g=200;b=150", prefix=";", delimiter=";")}),
        (
            NULLABLE_OBJECT_SCHEMA,
            "matrix",
            True,
            {"color": DelimitedObject(";r=100;g=200;b=150", prefix=";", delimiter=";")},
        ),
    ],
)
def test_path_serialization_styles_openapi3(ctx, schema, style, explode, expected):
    schema = ctx.openapi.load_schema(
        {
            "/teapot/{color}": {
                "get": {
                    "summary": "Test",
                    "parameters": [
                        {
                            "name": "color",
                            "in": "path",
                            "required": True,
                            "schema": schema,
                            "style": style,
                            "explode": explode,
                        }
                    ],
                }
            }
        },
    )

    @run_given(case=schema["/teapot/{color}"]["GET"].as_strategy(), max_examples=100)
    def test(case):
        assert case.path_parameters == expected


@pytest.mark.hypothesis_nested
def test_query_serialization_styles_openapi_multiple_params(ctx):
    raw_schema = make_openapi_schema(
        {
            "name": "color1",
            "in": "query",
            "required": True,
            "schema": ARRAY_SCHEMA,
            "explode": False,
            "style": "pipeDelimited",
        },
        {
            "name": "color2",
            "in": "query",
            "required": True,
            "schema": ARRAY_SCHEMA,
            "explode": False,
            "style": "spaceDelimited",
        },
    )
    assert_generates(ctx, raw_schema, ({"color1": "blue|black|brown", "color2": "blue black brown"},), "query")


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("collection_format", "expected"),
    [
        ("csv", {"color": "blue,black,brown"}),
        ("ssv", {"color": "blue black brown"}),
        ("tsv", {"color": "blue\tblack\tbrown"}),
        ("pipes", {"color": "blue|black|brown"}),
        ("multi", {"color": ["blue", "black", "brown"]}),
    ],
)
def test_query_serialization_styles_swagger2(ctx, collection_format, expected):
    raw_schema = {
        "swagger": "2.0",
        "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
        "host": "127.0.0.1:8888",
        "basePath": "/",
        "schemes": ["http"],
        "produces": ["application/json"],
        "paths": {
            "/teapot": {
                "get": {
                    "parameters": [
                        {
                            "name": "color",
                            "in": "query",
                            "required": True,
                            "type": "array",
                            "items": {"type": "string"},
                            "collectionFormat": collection_format,
                            "enum": [["blue", "black", "brown"]],
                        }
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }
    assert_generates(ctx, raw_schema, (expected,), "query")


@pytest.mark.parametrize(
    ("outer", "inner", "expected"),
    [
        (",", "|", "30000142|30000144,50000001|50000002"),
        ("|", ",", "30000142,30000144|50000001,50000002"),
        (" ", "\t", "30000142\t30000144 50000001\t50000002"),
    ],
    ids=["csv-of-pipes", "pipes-of-csv", "ssv-of-tsv"],
)
def test_swagger2_nested_collection_format_converter(outer, inner, expected):
    converter = delimited_nested_array("connections", outer=outer, inner=inner)
    item = {"connections": [[30000142, 30000144], [50000001, 50000002]]}
    assert converter(item) == {"connections": expected}


@pytest.mark.parametrize(
    ("definitions", "item", "expected"),
    [
        (
            [{"name": "X", "in": "header", "type": "array", "items": {"type": "string"}}],
            {"X": ["a", "b"]},
            {"X": "a,b"},
        ),
        (
            [
                {"name": "a", "in": "query", "type": "array", "collectionFormat": "multi"},
                {"name": "b", "in": "query", "type": "array"},
            ],
            {"a": [1, 2], "b": [1, 2]},
            {"a": [1, 2], "b": "1,2"},
        ),
        (
            [
                {
                    "name": "c",
                    "in": "query",
                    "type": "array",
                    "collectionFormat": "pipes",
                    "items": {"type": "array", "collectionFormat": "multi"},
                }
            ],
            {"c": [[1, 2], [3]]},
            {"c": "1,2|3"},
        ),
    ],
    ids=["header-array", "after-multi-parameter", "unknown-inner-format-defaults-to-csv"],
)
def test_swagger2_parameter_serialization(definitions, item, expected):
    assert serialize_swagger2_parameters(definitions)(dict(item)) == expected


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("outer_format", "inner_format", "expected"),
    [
        ("csv", "pipes", {"connections": "30000142|30000144,50000001|50000002"}),
        ("pipes", "csv", {"connections": "30000142,30000144|50000001,50000002"}),
        ("ssv", "tsv", {"connections": "30000142\t30000144 50000001\t50000002"}),
        # Inner `collectionFormat` omitted, so it defaults to csv
        ("pipes", None, {"connections": "30000142,30000144|50000001,50000002"}),
    ],
    ids=["csv-of-pipes", "pipes-of-csv", "ssv-of-tsv", "pipes-of-default-csv"],
)
def test_query_serialization_nested_swagger2(ctx, outer_format, inner_format, expected):
    items = {"type": "array", "items": {"type": "integer"}}
    if inner_format is not None:
        items["collectionFormat"] = inner_format
    raw_schema = ctx.openapi.build_schema(
        {
            "/teapot": {
                "get": {
                    "parameters": [
                        {
                            "name": "connections",
                            "in": "query",
                            "required": True,
                            "type": "array",
                            "items": items,
                            "collectionFormat": outer_format,
                            "enum": [[[30000142, 30000144], [50000001, 50000002]]],
                        }
                    ],
                }
            }
        },
        version="2.0",
    )
    assert_generates(ctx, raw_schema, (expected,), "query")


INTEGER_FORM_ARRAY = {"name": "ids", "in": "formData", "type": "array", "items": {"type": "integer"}}
NESTED_FORM_ARRAY = {**INTEGER_FORM_ARRAY, "items": {"type": "array", "items": {"type": "integer"}}}


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize("media_type", ["application/x-www-form-urlencoded", "multipart/form-data"])
@pytest.mark.parametrize(
    ("parameter", "value", "expected"),
    [
        (INTEGER_FORM_ARRAY, [1, 2], ["1,2"]),
        ({**INTEGER_FORM_ARRAY, "collectionFormat": "csv"}, [1, 2], ["1,2"]),
        ({**INTEGER_FORM_ARRAY, "collectionFormat": "ssv"}, [1, 2], ["1 2"]),
        ({**INTEGER_FORM_ARRAY, "collectionFormat": "tsv"}, [1, 2], ["1\t2"]),
        ({**INTEGER_FORM_ARRAY, "collectionFormat": "pipes"}, [1, 2], ["1|2"]),
        ({**INTEGER_FORM_ARRAY, "collectionFormat": "multi"}, [1, 2], ["1", "2"]),
        ({**NESTED_FORM_ARRAY, "collectionFormat": "pipes"}, [[1, 2], [3]], ["1,2|3"]),
        ({**NESTED_FORM_ARRAY, "collectionFormat": "multi"}, [[1, 2], [3]], ["1,2", "3"]),
        ({**INTEGER_FORM_ARRAY, "allowEmptyValue": True}, [1, 2], ["1,2"]),
        ({**INTEGER_FORM_ARRAY, "allowEmptyValue": True}, "", [""]),
        ({**INTEGER_FORM_ARRAY, "items": {"type": "string", "format": "binary"}}, [b"x", b"y"], ["x", "y"]),
        ({**INTEGER_FORM_ARRAY, "items": {"type": "file"}}, [b"x", b"y"], ["x", "y"]),
        (INTEGER_FORM_ARRAY, [None, True, {"a": 1}], ['null,true,{"a": 1}']),
        (INTEGER_FORM_ARRAY, {"a": 1}, ['{"a": 1}']),
        (INTEGER_FORM_ARRAY, None, [""]),
    ],
    ids=[
        "default",
        "csv",
        "ssv",
        "tsv",
        "pipes",
        "multi",
        "nested-pipes",
        "nested-multi",
        "allow-empty-value",
        "allow-empty-value-blank",
        "binary-items",
        "file-items",
        "non-integer-items",
        "object",
        "null",
    ],
)
def test_form_array_follows_collection_format_swagger2(ctx, transport, media_type, parameter, value, expected):
    app = ctx.openapi.make_flask_app(
        {"/upload": {"post": {"consumes": [media_type], "parameters": [parameter]}}}, version="2.0"
    )

    @app.route("/api/upload", methods=["POST"])
    def upload():
        return jsonify(request.form.getlist("ids"))

    if transport == "wsgi":
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    else:
        schema = ctx.openapi.load_app_schema(app)
    case = schema["/upload"]["POST"].Case(body={"ids": value}, media_type=media_type)
    assert case.call().json() == expected
    assert case.body == {"ids": value}


@pytest.mark.parametrize(("item", "expected"), [({}, {}), ({"key": 1}, {"key": "TEST"})])
def test_item_is_missing(item, expected):
    @conversion
    def convert_func(data, name):
        data[name] = "TEST"

    convert_func("key")(item)

    assert item == expected


class JSONString(Prefixed):
    def prepare(self, value):
        return json.loads(unquote(value))


JSON_MEDIA_TYPES = ["application/json", "application/json; charset=utf-8", "application/vnd.api+json"]


@pytest.mark.parametrize("media_type", JSON_MEDIA_TYPES)
def test_content_serialization(ctx, media_type):
    raw_schema = make_openapi_schema(
        {"name": "filter", "in": "query", "required": True, "content": {media_type: {"schema": OBJECT_SCHEMA}}}
    )
    assert_generates(ctx, raw_schema, ({"filter": JSONString('{"r": "100", "g": "200", "b": "150"}')},), "query")


@pytest.mark.hypothesis_nested
@given(st.data())
@settings(max_examples=5, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_querystring_urlencoded_default_serialization(ctx, data):
    # Example from OAS 3.2: {"foo": "a + b", "bar": true} -> foo=a+%2B+b&bar=true
    operation = ctx.openapi.load_operation(
        "GET /teapot",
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
                                "properties": {
                                    "foo": {"type": "string", "enum": ["a + b"]},
                                    "bar": {"type": "boolean", "enum": [True]},
                                },
                                "required": ["foo", "bar"],
                                "additionalProperties": False,
                            }
                        }
                    },
                }
            ],
        },
        version="3.2.0",
    )
    case = data.draw(operation.as_strategy())
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
    prepared = requests.Request("GET", "http://127.0.0.1:1/teapot", params=kwargs["params"]).prepare()
    query_string = urlsplit(prepared.url).query
    assert query_string in ("foo=a+%2B+b&bar=true", "bar=true&foo=a+%2B+b")


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("encoding", "expected"),
    [
        ({"style": "pipeDelimited", "explode": False}, "1.1|1.1|1.1|1.1"),
        ({"explode": False}, "1.1,1.1,1.1,1.1"),
        ({"style": "spaceDelimited"}, "1.1 1.1 1.1 1.1"),
        ({"style": "form"}, [1.1, 1.1, 1.1, 1.1]),
    ],
    ids=["pipe-delimited", "default-style", "default-explode-non-form", "default-explode-form"],
)
@given(data=st.data())
@settings(max_examples=5, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_querystring_urlencoded_uses_encoding_styles(ctx, data, encoding, expected):
    operation = ctx.openapi.load_operation(
        "GET /teapot",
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
                                "properties": {
                                    "bbox": {
                                        "type": "array",
                                        "minItems": 4,
                                        "maxItems": 4,
                                        "items": {"type": "number", "enum": [1.1]},
                                    }
                                },
                                "required": ["bbox"],
                                "additionalProperties": False,
                            },
                            "encoding": {"bbox": encoding},
                        }
                    },
                }
            ],
        },
        version="3.2.0",
    )
    case = data.draw(operation.as_strategy())
    assert case.query == {"bbox": expected}


@pytest.mark.parametrize(
    "declared_media_type",
    ["application/x-www-form-urlencoded", "application/x-www-form-urlencoded; charset=utf-8"],
    ids=["plain", "with-parameters"],
)
def test_urlencoded_body_with_media_type_parameters(ctx, declared_media_type):
    operation = ctx.openapi.load_operation(
        "POST /form",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "o": {"type": "object", "properties": {"x": {"type": "integer"}}},
                        "b": {"type": "boolean"},
                    },
                },
                media_type=declared_media_type,
            ),
        },
    )
    [case] = generate_many(operation.as_strategy(), 1)
    case.body = {"o": {"x": 1}, "b": True}
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
    prepared = requests.Request(kwargs["method"], kwargs["url"], data=kwargs["data"]).prepare()
    assert sorted(prepared.body.split("&")) == ["b=true", "x=1"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"a": [1, 2], "b": "x"}, "a=1&a=2&b=x"),
        ({"b": True, "n": None, "a": [False, None]}, "b=true&n=null&a=false&a=null"),
    ],
    ids=["plain", "json-literals"],
)
def test_urlencoded_body_with_undeclared_media_type(ctx, body, expected):
    operation = ctx.openapi.load_operation(
        "POST /form", {"requestBody": ctx.openapi.request_body({"type": "object"}, media_type="application/json")}
    )
    case = operation.Case(body=body, media_type="application/x-www-form-urlencoded")
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
    prepared = requests.Request(kwargs["method"], kwargs["url"], data=kwargs["data"]).prepare()
    assert prepared.body == expected


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"o": {"type": "object"}}},
        {"allOf": [{"type": "object", "properties": {"o": {"type": "object"}}}]},
        {"allOf": [{"$ref": "#/components/schemas/Form"}]},
        {"$ref": "#/components/schemas/ExtendedForm"},
    ],
    ids=["properties", "all-of", "all-of-ref", "ref-to-all-of-ref"],
)
def test_urlencoded_body_follows_property_encoding(ctx, schema):
    operation = ctx.openapi.load_operation(
        "POST /form",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": schema,
                        "encoding": {"o": {"style": "deepObject"}},
                    }
                },
            },
        },
        components={
            "schemas": {
                "Form": {"type": "object", "properties": {"o": {"type": "object"}}},
                "ExtendedForm": {"allOf": [{"$ref": "#/components/schemas/Form"}]},
            }
        },
    )
    [case] = generate_many(operation.as_strategy(), 1)
    case.body = {"o": {"x": 1}}
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
    prepared = requests.Request(kwargs["method"], kwargs["url"], data=kwargs["data"]).prepare()
    assert prepared.body == "o%5Bx%5D=1"


@pytest.mark.parametrize("media_type", JSON_MEDIA_TYPES)
def test_querystring_json_serialization_is_sent_as_raw_query(ctx, media_type):
    # Example from OAS 3.2: {"numbers":[1,2],"flag":null}
    # -> %7B%22numbers%22%3A%5B1%2C2%5D%2C%22flag%22%3Anull%7D
    operation = ctx.openapi.load_operation(
        "GET /teapot",
        {
            "parameters": [
                {
                    "name": "ignored",
                    "in": "querystring",
                    "required": True,
                    "content": {
                        media_type: {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "numbers": {"type": "array", "enum": [[1, 2]]},
                                    "flag": {"type": "null"},
                                },
                                "required": ["numbers", "flag"],
                                "additionalProperties": False,
                            }
                        }
                    },
                }
            ],
        },
        version="3.2.0",
    )

    @run_given(case=operation.as_strategy(), max_examples=5)
    def test(case):
        kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
        assert json.loads(unquote(kwargs["params"])) == {"numbers": [1, 2], "flag": None}


# A `querystring` parameter may generate no query pairs at all (e.g. an empty string payload).
_EMPTY_QUERYSTRING_CONTENTS = (
    {"text/plain": {"schema": {"type": "string", "enum": [""]}}},
    {
        "application/x-www-form-urlencoded": {
            "schema": {"type": "object", "properties": [], "additionalProperties": False}
        }
    },
)


@pytest.mark.hypothesis_nested
@given(st.data())
@settings(max_examples=5, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_querystring_without_content_sends_no_query(ctx, data):
    for content in _EMPTY_QUERYSTRING_CONTENTS:
        operation = ctx.openapi.load_operation(
            "GET /teapot",
            {
                "parameters": [{"name": "ignored", "in": "querystring", "required": True, "content": content}],
            },
            version="3.2.0",
        )
        case = data.draw(operation.as_strategy())
        assert case.query == {}
        assert case.as_transport_kwargs(base_url="http://127.0.0.1:1")["params"] == {}


def test_querystring_binary_serialization_is_sent_as_raw_query(ctx):
    schemathesis.openapi.format("binary", st.just(b"\xff\x00A"))
    operation = ctx.openapi.load_operation(
        "GET /teapot",
        {
            "parameters": [
                {
                    "name": "ignored",
                    "in": "querystring",
                    "required": True,
                    "content": {
                        "application/octet-stream": {"schema": {"type": "string", "format": "binary", "minLength": 3}}
                    },
                }
            ],
        },
        version="3.2.0",
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        assert prepared_query_string(case) == "%FF%00A"


DELIMITED_ARRAY_SCHEMA = {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "string", "enum": ["a,b"]}}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("paths", "version", "operation_path", "expected_url"),
    [
        (
            {
                "/teapot": {
                    "get": {
                        "parameters": [
                            {
                                "name": "tags",
                                "in": "query",
                                "required": True,
                                "explode": False,
                                "schema": DELIMITED_ARRAY_SCHEMA,
                            }
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            "3.0.2",
            "/teapot",
            "http://127.0.0.1:1/teapot?tags=a%2Cb,a%2Cb",
        ),
        (
            {
                "/teapot/{tags}": {
                    "get": {
                        "parameters": [
                            {"name": "tags", "in": "path", "required": True, "schema": DELIMITED_ARRAY_SCHEMA}
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            "3.0.2",
            "/teapot/{tags}",
            "http://127.0.0.1:1/teapot/a%2Cb,a%2Cb",
        ),
        (
            {
                "/teapot": {
                    "get": {
                        "parameters": [
                            {
                                "name": "tags",
                                "in": "query",
                                "required": True,
                                "collectionFormat": "csv",
                                **DELIMITED_ARRAY_SCHEMA,
                            }
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            "2.0",
            "/teapot",
            "http://127.0.0.1:1/teapot?tags=a%2Cb,a%2Cb",
        ),
        (
            {
                "/teapot/{tags}": {
                    "get": {
                        "parameters": [
                            {
                                "name": "tags",
                                "in": "path",
                                "required": True,
                                "collectionFormat": "csv",
                                **DELIMITED_ARRAY_SCHEMA,
                            }
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            "2.0",
            "/teapot/{tags}",
            "http://127.0.0.1:1/teapot/a%2Cb,a%2Cb",
        ),
    ],
    ids=["openapi-form", "openapi-simple-path", "swagger-csv", "swagger-csv-path"],
)
def test_array_parameter_keeps_delimiter_literal(ctx, paths, version, operation_path, expected_url):
    # Items are percent-encoded but the separator stays literal, so a server can split the array back.
    schema = ctx.openapi.load_schema(paths, version=version)

    @run_given(case=schema[operation_path]["GET"].as_strategy(), max_examples=5)
    def test(case):
        kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
        prepared = requests.Request("GET", kwargs["url"], params=kwargs["params"]).prepare()
        assert prepared.url == expected_url


STYLED_ARRAY_SCHEMA = {"type": "array", "enum": [["a,b", "c"]]}
STYLED_OBJECT_SCHEMA = {
    "type": "object",
    "properties": {"k": {"type": "string", "enum": ["x,y"]}},
    "required": ["k"],
    "additionalProperties": False,
}


def prepared_path(case):
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
    return urlsplit(requests.Request("GET", kwargs["url"]).prepare().url).path


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("style", "explode", "schema", "expected"),
    [
        ("matrix", False, {"type": "integer", "enum": [7]}, "/teapot/;p=7"),
        ("matrix", False, STYLED_ARRAY_SCHEMA, "/teapot/;p=a%2Cb,c"),
        ("matrix", True, STYLED_ARRAY_SCHEMA, "/teapot/;p=a%2Cb;p=c"),
        ("matrix", False, STYLED_OBJECT_SCHEMA, "/teapot/;p=k,x%2Cy"),
        ("matrix", True, STYLED_OBJECT_SCHEMA, "/teapot/;k=x%2Cy"),
        ("label", False, {"type": "integer", "minimum": 0, "maximum": 0}, "/teapot/.0"),
        ("label", False, {"type": "boolean", "enum": [False]}, "/teapot/.false"),
        ("label", False, STYLED_ARRAY_SCHEMA, "/teapot/.a%2Cb,c"),
        ("label", False, STYLED_OBJECT_SCHEMA, "/teapot/.k,x%2Cy"),
        ("label", True, STYLED_OBJECT_SCHEMA, "/teapot/.k=x%2Cy"),
        ("simple", False, STYLED_OBJECT_SCHEMA, "/teapot/k,x%2Cy"),
        ("simple", True, STYLED_OBJECT_SCHEMA, "/teapot/k=x%2Cy"),
        ("label", False, {"type": "string", "enum": ["a/b"]}, "/teapot/.a%2Fb"),
    ],
    ids=[
        "matrix-primitive",
        "matrix-array",
        "matrix-array-explode",
        "matrix-object",
        "matrix-object-explode",
        "label-zero",
        "label-false",
        "label-array",
        "label-object",
        "label-object-explode",
        "simple-object",
        "simple-object-explode",
        "label-slash",
    ],
)
def test_path_style_delimiters_stay_literal(ctx, style, explode, schema, expected):
    # Matrix and label parsers split the raw segment on literal delimiters; only the values are encoded.
    operation = ctx.openapi.load_operation(
        "GET /teapot/{p}",
        {
            "parameters": [
                {
                    "name": "p",
                    "in": "path",
                    "required": True,
                    "style": style,
                    "explode": explode,
                    "schema": schema,
                }
            ],
        },
    )

    assert fuzzing_rendered(operation, prepared_path) == {expected}
    assert coverage_rendered(operation, prepared_path) == {expected}


_WIRE_FORM_ARRAY = [None, True, False, 1, 1.5, "x"]


def openapi3_delimited_parameter(style):
    return {
        "name": "color",
        "in": "query",
        "required": True,
        "style": style,
        "explode": False,
        "schema": {"type": "array", "enum": [_WIRE_FORM_ARRAY], "example": _WIRE_FORM_ARRAY},
    }


def swagger2_delimited_parameter(collection_format):
    return {
        "name": "color",
        "in": "query",
        "required": True,
        "type": "array",
        "collectionFormat": collection_format,
        "items": {},
        "enum": [_WIRE_FORM_ARRAY],
        "x-example": _WIRE_FORM_ARRAY,
    }


def prepared_query_string(case):
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1:1")
    return urlsplit(requests.Request("GET", kwargs["url"], params=kwargs["params"]).prepare().url).query


def fuzzing_rendered(operation, render):
    found = {render(case) for case in generate_many(operation.as_strategy(), 5)}
    return found


def examples_rendered(operation, render):
    found = set()
    for strategy in get_strategies_from_examples(operation):

        @given(case=strategy)
        @settings(max_examples=1, deadline=None, suppress_health_check=list(HealthCheck))
        def test(case):
            found.add(render(case))

        test()
    return found


def coverage_rendered(operation, render):
    operation.schema.config.phases.coverage.unexpected_methods = set()
    return {
        render(case)
        for case in operation.schema.iter_coverage_cases(
            operation,
            generation_modes=[GenerationMode.POSITIVE],
            generation_config=operation.schema.config.generation,
        )
    }


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("parameter", "version", "expected"),
    [
        (openapi3_delimited_parameter("pipeDelimited"), "3.0.2", "color=null%7Ctrue%7Cfalse%7C1%7C1.5%7Cx"),
        (openapi3_delimited_parameter("spaceDelimited"), "3.0.2", "color=null%20true%20false%201%201.5%20x"),
        (openapi3_delimited_parameter("form"), "3.0.2", "color=null,true,false,1,1.5,x"),
        (swagger2_delimited_parameter("pipes"), "2.0", "color=null%7Ctrue%7Cfalse%7C1%7C1.5%7Cx"),
        (swagger2_delimited_parameter("ssv"), "2.0", "color=null%20true%20false%201%201.5%20x"),
        (swagger2_delimited_parameter("tsv"), "2.0", "color=null%09true%09false%091%091.5%09x"),
        (swagger2_delimited_parameter("csv"), "2.0", "color=null,true,false,1,1.5,x"),
    ],
    ids=["pipeDelimited", "spaceDelimited", "form", "pipes", "ssv", "tsv", "csv"],
)
def test_delimited_query_items_use_json_wire_form(ctx, parameter, version, expected):
    operation = ctx.openapi.load_operation("GET /teapot", {"parameters": [parameter]}, version=version)

    assert fuzzing_rendered(operation, prepared_query_string) == {expected}
    assert examples_rendered(operation, prepared_query_string) == {expected}
    assert coverage_rendered(operation, prepared_query_string) == {expected}


@pytest.mark.hypothesis_nested
def test_delimited_form_items_use_json_wire_form(ctx):
    parameter = {**swagger2_delimited_parameter("pipes"), "in": "formData", "example": _WIRE_FORM_ARRAY}
    operation = ctx.openapi.load_operation(
        "POST /teapot",
        {"consumes": ["application/x-www-form-urlencoded"], "parameters": [parameter]},
        version="2.0",
    )

    def sent_body(case):
        return requests.Request(**case.as_transport_kwargs(base_url="http://127.0.0.1:1")).prepare().body

    expected = {"color=null%7Ctrue%7Cfalse%7C1%7C1.5%7Cx"}
    assert fuzzing_rendered(operation, sent_body) == expected
    assert examples_rendered(operation, sent_body) == expected
    assert coverage_rendered(operation, sent_body) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param([None], "null", id="null"),
        pytest.param([True, False], "true|false", id="booleans"),
        pytest.param([1, -2, 1.5], "1|-2|1.5", id="numbers"),
        pytest.param(["true", "null"], "true|null", id="strings-already-text"),
        pytest.param([{"a": True}], '{"a": true}', id="object-item-as-json"),
        pytest.param([[None]], "[null]", id="array-item-as-json"),
        pytest.param(None, "", id="whole-value-null"),
    ],
)
def test_delimited_encoded_item_rendering(value, expected):
    assert delimited_encoded_array("color", delimiter="|")({"color": value})["color"] == expected


_RESERVED_VALUE = "a/b?c:d@e!$'()*,;[]&=+# %é%41"


_RESERVED_ARRAY = ["a/b", "c&d", 1]


def reserved_parameter(value, allow_reserved, **extra):
    return {
        "name": "q",
        "in": "query",
        "required": True,
        "allowReserved": allow_reserved,
        "schema": {"type": "array" if isinstance(value, list) else "string", "enum": [value], "example": value},
        **extra,
    }


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        pytest.param(
            reserved_parameter(_RESERVED_VALUE, True),
            "q=a/b?c:d@e!$'()*,;[]%26%3D%2B%23%20%25%C3%A9%2541",
            id="string-allow-reserved",
        ),
        pytest.param(
            reserved_parameter(_RESERVED_VALUE, False),
            "q=a%2Fb%3Fc%3Ad%40e%21%24%27%28%29%2A%2C%3B%5B%5D%26%3D%2B%23+%25%C3%A9%2541",
            id="string-default",
        ),
        pytest.param(
            reserved_parameter(_RESERVED_ARRAY, True),
            "q=a/b&q=c%26d&q=1",
            id="exploded-array-allow-reserved",
        ),
        pytest.param(
            reserved_parameter(_RESERVED_ARRAY, True, explode=False),
            "q=a/b,c%26d,1",
            id="delimited-array-allow-reserved",
        ),
        pytest.param(
            reserved_parameter(_RESERVED_ARRAY, False, explode=False),
            "q=a%2Fb,c%26d,1",
            id="delimited-array-default",
        ),
    ],
)
def test_allow_reserved_query_wire_form(ctx, parameter, expected):
    operation = ctx.openapi.load_operation("GET /teapot", {"parameters": [parameter]})

    assert fuzzing_rendered(operation, prepared_query_string) == {expected}
    assert examples_rendered(operation, prepared_query_string) == {expected}
    assert coverage_rendered(operation, prepared_query_string) == {expected}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("allow_reserved", "expected"),
    [
        (True, "q=a/b?c:d@e!$'()*,;[]%26%3D%2B%23%20%25%C3%A9%2541"),
        (False, "q=a%2Fb%3Fc%3Ad%40e%21%24%27%28%29%2A%2C%3B%5B%5D%26%3D%2B%23+%25%C3%A9%2541"),
    ],
    ids=["allow-reserved", "default"],
)
def test_allow_reserved_querystring_encoding_wire_form(ctx, allow_reserved, expected):
    operation = ctx.openapi.load_operation(
        "GET /teapot",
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
                                "properties": {"q": {"type": "string", "enum": [_RESERVED_VALUE]}},
                                "required": ["q"],
                                "additionalProperties": False,
                            },
                            "encoding": {"q": {"allowReserved": allow_reserved}},
                        }
                    },
                }
            ],
        },
        version="3.2.0",
    )

    assert fuzzing_rendered(operation, prepared_query_string) == {expected}


def wire_form_parameters(location):
    return [
        {
            "name": "flag",
            "in": location,
            "required": True,
            "schema": {"type": "boolean", "enum": [True], "example": True},
        },
        {"name": "opt", "in": location, "required": True, "schema": {"type": ["string", "null"], "enum": [None]}},
        {
            "name": "arr",
            "in": location,
            "required": True,
            "explode": False,
            "schema": {"type": "array", "enum": [_WIRE_FORM_ARRAY], "example": _WIRE_FORM_ARRAY},
        },
    ]


_WIRE_FORM_RENDERED = (("arr", "null,true,false,1,1.5,x"), ("flag", "true"), ("opt", "null"))


def rendered_parameters(case, container):
    return tuple(sorted(getattr(case, container).items()))


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(("location", "container"), [("header", "headers"), ("cookie", "cookies")])
def test_header_and_cookie_values_use_json_wire_form(ctx, location, container):
    operation = ctx.openapi.load_operation(
        "GET /teapot",
        {
            "parameters": wire_form_parameters(location),
        },
        version="3.1.0",
    )

    render = partial(rendered_parameters, container=container)

    assert fuzzing_rendered(operation, render) == {_WIRE_FORM_RENDERED}
    assert examples_rendered(operation, render) == {_WIRE_FORM_RENDERED}
    assert coverage_rendered(operation, render) == {_WIRE_FORM_RENDERED}


def wire_value(case, location):
    if location == "query":
        return prepared_query_string(case)
    if location == "path":
        return unquote(urlsplit(case.as_transport_kwargs(base_url="http://127.0.0.1:1")["url"]).path)
    return case.headers["p"] if location == "header" else case.cookies["p"]


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("location", "schema", "extra", "expected"),
    [
        ("query", {"type": ["object", "null"], "enum": [{"a": "x"}]}, {}, "a=x"),
        ("query", {"type": ["object", "null"], "enum": [{"a": "x"}]}, {"style": "deepObject"}, "p%5Ba%5D=x"),
        (
            "query",
            {"type": ["array", "null"], "enum": [["x", "y"]]},
            {"style": "pipeDelimited", "explode": False},
            "p=x%7Cy",
        ),
        ("header", {"type": ["object", "null"], "enum": [{"a": "x"}]}, {}, "a,x"),
        ("header", {"type": ["array", "null"], "enum": [["x", "y"]]}, {}, "x,y"),
        ("cookie", {"type": ["object", "null"], "enum": [{"a": "x"}]}, {}, "a=x"),
        ("cookie", {"type": ["array", "null"], "enum": [["x", "y"]]}, {}, "x,y"),
        ("path", {"type": ["object", "null"], "enum": [{"a": "x"}]}, {}, "/teapot/a,x"),
        ("path", {"type": ["array", "null"], "enum": [["x", "y"]]}, {}, "/teapot/x,y"),
        ("query", {"type": ["array", "null"], "enum": [["x", "y"]]}, {}, "p=x&p=y"),
        ("query", {"type": ["array", "null"], "enum": [None]}, {}, "p=null"),
    ],
    ids=[
        "query-object",
        "query-object-deepObject",
        "query-array-pipeDelimited",
        "header-object",
        "header-array",
        "cookie-object",
        "cookie-array",
        "path-object",
        "path-array",
        "query-array-form-explode",
        "query-array-null",
    ],
)
def test_type_list_parameters_use_declared_style(ctx, location, schema, extra, expected):
    path = "/teapot/{p}" if location == "path" else "/teapot"
    parameter = {"name": "p", "in": location, "required": True, "schema": schema, **extra}
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]}, version="3.1.0")

    assert fuzzing_rendered(operation, partial(wire_value, location=location)) == {expected}


@pytest.mark.parametrize(
    ("schema", "value", "expected"),
    [
        pytest.param({"properties": {"a": {}}}, {"a": "x"}, "a=x", id="implicit-object"),
        pytest.param({"properties": {"a": {}}}, "x", "x", id="implicit-object-scalar-value"),
        pytest.param({"additionalProperties": {}}, {"a": "x"}, "a=x", id="implicit-object-additional-properties"),
        pytest.param({"items": {}}, ["x", "y"], "x,y", id="implicit-array"),
        pytest.param({"prefixItems": [{}]}, ["x", "y"], "x,y", id="implicit-array-prefix-items"),
        pytest.param({"type": ["object", "null"]}, None, "null", id="type-list-null-value"),
        pytest.param({"type": ["object", "array"]}, ["x", "y"], "x,y", id="type-list-both-array-value"),
    ],
)
def test_header_serialization_follows_value_shape(schema, value, expected):
    serializer = serialize_openapi3_parameters([{"name": "p", "in": "header", "explode": True, "schema": schema}])
    assert serializer({"p": value}) == {"p": expected}


OBJECT_ITEMS = {"type": "array", "items": {"type": "object"}}


@pytest.mark.parametrize(
    ("serializer", "definition", "value", "expected"),
    [
        pytest.param(
            serialize_openapi3_parameters,
            {"name": "p", "in": "header", "schema": OBJECT_ITEMS},
            [{"a": 1, "b": None}, True],
            '{"a": 1, "b": null},true',
            id="header-array",
        ),
        pytest.param(
            serialize_openapi3_parameters,
            {"name": "p", "in": "query", "explode": False, "schema": OBJECT_ITEMS},
            [{"a": 1, "b": None}, True],
            '{"a": 1, "b": null},true',
            id="query-array",
        ),
        pytest.param(
            serialize_openapi3_parameters,
            {"name": "p", "in": "header", "schema": {"type": "object"}},
            {"a": [1, False]},
            "a,[1, false]",
            id="header-object",
        ),
        pytest.param(
            serialize_swagger2_parameters,
            {"name": "p", "in": "query", "type": "object"},
            {"a": [1, True]},
            '{"a": [1, true]}',
            id="swagger2-query-object",
        ),
    ],
)
def test_nested_containers_use_json_wire_form(serializer, definition, value, expected):
    assert serializer([definition])({"p": value}) == {"p": expected}


def make_array_schema(location, style):
    return {
        "name": "bbox",
        "in": location,
        "required": True,
        "schema": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "number", "enum": [1.1]}},
        "style": style,
        "explode": False,
    }


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        (
            make_array_schema("query", "form"),
            ({"bbox": "1.1,1.1,1.1,1.1"},),
        ),
        (
            make_array_schema("path", "label"),
            ({"bbox": ".1.1,1.1,1.1,1.1"},),
        ),
        (
            make_array_schema("path", "matrix"),
            ({"bbox": ";bbox=1.1,1.1,1.1,1.1"},),
        ),
        (
            {
                "name": "bbox",
                "in": "query",
                "schema": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 2,
                    "items": {"type": "number", "enum": [1]},
                    "nullable": True,
                },
                "style": "form",
                "explode": False,
                "required": True,
            },
            ({"bbox": "1,1"}, {"bbox": ""}),
        ),
    ],
)
def test_non_string_serialization(ctx, parameter, expected):
    # GH: #651
    raw_schema = make_openapi_schema(parameter)
    assert_generates(ctx, raw_schema, expected, parameter["in"])


@pytest.mark.parametrize(
    ("func", "kwargs"),
    [
        (delimited_array, {"delimiter": ","}),
        (deep_object, {}),
        (comma_delimited_object, {}),
        (delimited_object, {}),
        (extracted_object, {}),
        (label_primitive, {}),
        (label_array, {"explode": True}),
        (label_array, {"explode": False}),
        (label_object, {"explode": True}),
        (label_object, {"explode": False}),
        (matrix_primitive, {}),
        (matrix_array, {"explode": True}),
        (matrix_array, {"explode": False}),
        (matrix_object, {"explode": True}),
        (matrix_object, {"explode": False}),
        (simple_object, {"explode": True}),
        (simple_object, {"explode": False}),
    ],
)
def test_nullable_parameters(
    func,
    kwargs,
):
    assert func("foo", **kwargs)({"foo": None}) == {"foo": ""}


@pytest.mark.parametrize(
    "func", [deep_object, extracted_object, nested_object], ids=["deep-object", "extracted-object", "nested-object"]
)
def test_empty_exploded_object_expands_to_nothing(func):
    assert func("foo")({"foo": {}, "bar": "x"}) == {"bar": "x"}


def test_exploded_object_key_does_not_overwrite_declared_query_parameter(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "Version", {"type": "string", "enum": ["2016-11-15"]}),
                ctx.openapi.parameter(
                    "query",
                    "LaunchTemplate",
                    {
                        "type": "object",
                        "properties": {
                            "LaunchTemplateId": {"type": "string", "enum": ["lt-1"]},
                            "Version": {"type": "string", "enum": [""]},
                        },
                        "required": ["LaunchTemplateId", "Version"],
                        "additionalProperties": False,
                    },
                ),
            ],
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=5)
    def test(case):
        assert case.as_transport_kwargs(base_url="http://127.0.0.1:1")["params"] == {
            "LaunchTemplateId": "lt-1",
            "Version": "2016-11-15",
        }


@pytest.mark.parametrize(
    ("func", "kwargs", "value", "expected"),
    [
        (comma_delimited_object, {}, {"a": True, "b": None}, "a,true,b,null"),
        (delimited_object, {}, {"a": True, "b": None}, "a=true,b=null"),
        (delimited_nested_array, {"outer": "|", "inner": ","}, [[True, None], [False]], "true,null|false"),
        (label_primitive, {}, True, ".true"),
        (label_array, {"explode": True}, [True, None], ".true.null"),
        (label_array, {"explode": False}, [True, None], ".true,null"),
        (label_object, {"explode": True}, {"a": True, "b": None}, ".a=true.b=null"),
        (label_object, {"explode": False}, {"a": True, "b": None}, ".a,true,b,null"),
        (matrix_primitive, {}, False, ";foo=false"),
        (matrix_array, {"explode": True}, [True, None], ";foo=true;foo=null"),
        (matrix_array, {"explode": False}, [True, None], ";foo=true,null"),
        (matrix_object, {"explode": True}, {"a": True, "b": None}, ";a=true;b=null"),
        (matrix_object, {"explode": False}, {"a": True, "b": None}, ";foo=a,true,b,null"),
    ],
    ids=[
        "comma-delimited-object",
        "delimited-object",
        "delimited-nested",
        "label-primitive",
        "label-array-explode",
        "label-array",
        "label-object-explode",
        "label-object",
        "matrix-primitive",
        "matrix-array-explode",
        "matrix-array",
        "matrix-object-explode",
        "matrix-object",
    ],
)
def test_style_serializers_use_json_scalar_text(func, kwargs, value, expected):
    assert func("foo", **kwargs)({"foo": value}) == {"foo": expected}


def test_security_definition_parameter(ctx, testdir):
    schema = ctx.openapi.build_schema(
        {
            "/test": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter(
                            "body",
                            "body",
                            {
                                "type": "object",
                                "example": {"foo": "bar"},
                            },
                            required=None,
                        ),
                    ],
                }
            }
        },
        securityDefinitions={"token": {"type": "apiKey", "name": "Authorization", "in": "header"}},
        security=[{"token": []}],
        version="2.0",
    )
    testdir.make_test(
        """
@schema.parametrize()
@settings(phases=[Phase.explicit])
def test_(case):
    pass
        """,
        schema=schema,
    )
    result = testdir.runpytest("-v")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    "type_name",
    # `null` is no Open API type, but custom hooks can produce `None`.
    ["null", "string", "boolean", "array", "integer", "number"],
)
def test_unusual_form_schema(ctx, type_name):
    # GH-1152: a multipart schema that is neither an object nor bytes.
    operation = ctx.openapi.load_operation(
        "POST /multipart",
        {
            "requestBody": ctx.openapi.request_body({"type": type_name}, media_type="multipart/form-data"),
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=5)
    def test(case):
        assert_requests_call(case)
        kwargs = case.as_transport_kwargs()
        content_type = kwargs["headers"]["Content-Type"]
        assert content_type.startswith("multipart/form-data; boundary=")
        message = EmailMessage()
        message.attach(kwargs["data"])
        assert message.is_multipart()
        headers = case.as_transport_kwargs(headers={"Authorization": "Bearer FOO"})["headers"]
        assert headers["Content-Type"].startswith("multipart/form-data; boundary=")
        assert headers["Authorization"] == "Bearer FOO"
        # An explicit Content-Type wins, case-insensitively.
        headers = case.as_transport_kwargs(headers={"Content-Type": "text/plain"})["headers"]
        assert headers["Content-Type"] == "text/plain"
        headers = case.as_transport_kwargs(headers={"content-type": "text/plain"})["headers"]
        assert headers["content-type"] == "text/plain"
        assert list(headers) == [*list(get_default_headers()), SCHEMATHESIS_TEST_CASE_HEADER, "content-type"]


NESTED_OBJECT_SCHEMA = {
    "type": "object",
    "properties": {
        "pagination": {
            "type": "object",
            "properties": {
                "pageNumber": {"type": "integer"},
                "pageSize": {"type": "integer"},
            },
        },
    },
}


_NESTED_INPUT = {"pagination": {"pageNumber": 1, "pageSize": 10}}
_NESTED_EXPECTED = {"request[pagination][pageNumber]": 1, "request[pagination][pageSize]": 10}


@pytest.mark.parametrize(
    ("definition", "input_value", "expected"),
    [
        pytest.param(
            {
                "name": "request",
                "in": "query",
                "required": True,
                "schema": {"$ref": "#/x-bundled/Request", "x-bundled": {"Request": NESTED_OBJECT_SCHEMA}},
            },
            {"request": _NESTED_INPUT},
            _NESTED_EXPECTED,
            id="bundled-ref-nested",
        ),
        pytest.param(
            {"name": "request", "in": "query", "required": True, "schema": NESTED_OBJECT_SCHEMA},
            {"request": _NESTED_INPUT},
            {"pagination[pageNumber]": 1, "pagination[pageSize]": 10},
            id="inline-nested",
        ),
        pytest.param(
            {
                "name": "request",
                "in": "query",
                "required": True,
                "style": "deepObject",
                "explode": True,
                "schema": NESTED_OBJECT_SCHEMA,
            },
            {"request": _NESTED_INPUT},
            _NESTED_EXPECTED,
            id="deepObject-inline-nested",
        ),
        pytest.param(
            {
                "name": "id",
                "in": "query",
                "required": True,
                "schema": {
                    "type": "object",
                    "properties": {"role": {"type": "string"}, "firstName": {"type": "string"}},
                },
            },
            {"id": {"role": "admin", "firstName": "Alex"}},
            {"role": "admin", "firstName": "Alex"},
            id="flat-object-extracted",
        ),
        pytest.param(
            {"name": "id", "in": "query", "required": True, "schema": {"type": "object"}},
            {"id": {"tags": ["a", "b"], "meta": {}}},
            {"tags": ["a", "b"], "meta": {}},
            id="flat-object-extracted-container-values",
        ),
        pytest.param(
            {
                "name": "q",
                "in": "query",
                "required": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "foo-1": {"type": "string"},
                        "spam-1": {"$ref": "#/x-bundled/Spam", "x-bundled": {"Spam": NESTED_OBJECT_SCHEMA}},
                    },
                },
            },
            {"q": {"foo-1": "value", "spam-1": {"pagination": {"pageNumber": 1, "pageSize": 10}}}},
            {"foo-1": "value", "spam-1[pagination][pageNumber]": 1, "spam-1[pagination][pageSize]": 10},
            id="inline-object-with-ref-property",
        ),
        pytest.param(
            {"name": "page", "in": "query", "required": True, "schema": {"type": "integer"}},
            {"page": 42},
            {"page": 42},
            id="integer-passthrough",
        ),
        pytest.param(
            {"name": "anything", "in": "query", "required": True},
            {"anything": "ok"},
            {"anything": "ok"},
            id="no-schema-passthrough",
        ),
        pytest.param(
            {"name": "page", "in": "query", "required": False, "schema": _BRANCHING_SCHEMA},
            {"page": {"number": 1, "size": 50}},
            {"number": 1, "size": 50},
            id="branching-object-extracted",
        ),
        pytest.param(
            {"name": "page", "in": "query", "required": False, "schema": _BRANCHING_SCHEMA},
            {"page": 2},
            {"page": 2},
            id="branching-scalar-passthrough",
        ),
        pytest.param(
            {"name": "page", "in": "query", "style": "deepObject", "schema": _BRANCHING_SCHEMA},
            {"page": {"number": 1}},
            {"page[number]": 1},
            id="branching-object-deep-object",
        ),
        pytest.param(
            {"name": "page", "in": "query", "schema": {"allOf": [{"type": "object"}]}},
            {"page": {"a": 1}},
            {"a": 1},
            id="all-of-object-branch-extracted",
        ),
        pytest.param(
            {"name": "page", "in": "query", "schema": {"anyOf": [True, {"type": "object"}]}},
            {"page": {"a": 1}},
            {"a": 1},
            id="boolean-branch-skipped",
        ),
        pytest.param(
            {"name": "page", "in": "query", "schema": {"oneOf": [{"type": "integer"}, {"type": ["object", "null"]}]}},
            {"page": {"a": 1}},
            {"a": 1},
            id="type-list-object-branch-extracted",
        ),
        pytest.param(
            {
                "name": "page",
                "in": "query",
                "schema": {"oneOf": [{"$ref": "#/x-bundled/Page"}], "x-bundled": {"Page": {"type": "object"}}},
            },
            {"page": {"a": 1}},
            {"a": 1},
            id="bundled-ref-object-branch-extracted",
        ),
        pytest.param(
            {"name": "page", "in": "query", "schema": {"anyOf": [{"type": "integer"}, {"type": "string"}]}},
            {"page": {"a": 1}},
            {"page": {"a": 1}},
            id="no-object-branch-passthrough",
        ),
        pytest.param(
            {"name": "page", "in": "query", "explode": False, "schema": {"type": 1, "properties": {}}},
            {"page": {"a": 1}},
            {"page": {"a": 1}},
            id="malformed-type-passthrough",
        ),
        pytest.param(
            {"name": "raw", "in": "querystring", "content": {"text/plain": {"schema": {"type": "string"}}}},
            {"raw": b"a b&c\xff"},
            {RAW_QUERY_STRING_KEY: "a%20b%26c%FF"},
            id="querystring-bytes",
        ),
    ],
)
def test_query_parameter_serialization(definition, input_value, expected):
    serializer = serialize_openapi3_parameters([definition])
    actual = serializer(dict(input_value)) if serializer is not None else dict(input_value)
    assert actual == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(_NESTED_INPUT, _NESTED_EXPECTED, id="two-levels"),
        pytest.param(
            {"flat": "value", "nested": {"deep": {"leaf": True}}},
            {"request[flat]": "value", "request[nested][deep][leaf]": True},
            id="mixed-depths",
        ),
        pytest.param(
            {"items": [1, 2, 3]},
            {"request[items][0]": 1, "request[items][1]": 2, "request[items][2]": 3},
            id="list-property",
        ),
    ],
)
def test_nested_object_recursive_brackets(value, expected):
    assert nested_object("request")({"request": value}) == expected


@pytest.mark.parametrize(
    ("input_value", "expected"),
    [
        pytest.param("oops", {"request": "oops"}, id="non-dict-string"),
        pytest.param(42, {"request": 42}, id="non-dict-int"),
        pytest.param([], {"request": ""}, id="empty-list"),
        pytest.param(0, {"request": ""}, id="zero"),
        pytest.param({"meta": {}}, {"request[meta]": ""}, id="empty-nested-dict"),
        pytest.param({"items": []}, {"request[items]": ""}, id="empty-nested-list"),
        pytest.param({"items": ()}, {"request[items]": ""}, id="empty-tuple"),
        pytest.param({"items": (1, 2)}, {"request[items][0]": 1, "request[items][1]": 2}, id="tuple-list-like"),
    ],
)
def test_nested_object_corner_cases(input_value, expected):
    assert nested_object("request")({"request": input_value}) == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        pytest.param(None, False, id="none-schema"),
        pytest.param({}, False, id="empty-schema"),
        pytest.param({"type": "object"}, False, id="no-properties-key"),
        pytest.param({"type": "object", "properties": None}, False, id="properties-not-mapping"),
        pytest.param({"type": "object", "properties": {"x": True}}, False, id="boolean-property-schema-skipped"),
        pytest.param(
            {"type": "object", "properties": {"x": {"type": "integer"}}}, False, id="flat-primitive-properties"
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"x": {"type": ["object", "null"], "properties": {"y": {"type": "string"}}}},
            },
            True,
            id="type-list-object",
        ),
        pytest.param(
            {"type": "object", "properties": {"x": {"properties": {"y": {"type": "string"}}}}},
            True,
            id="implicit-object-via-properties",
        ),
        pytest.param({"type": "object", "properties": {"x": {"type": "object"}}}, True, id="object-type"),
        pytest.param(
            {"type": "object", "properties": {"x": True, "y": {"type": ["object", "null"]}}},
            True,
            id="type-list-object-after-boolean-property",
        ),
        pytest.param(
            {"type": "object", "properties": {"x": {"type": ["string", "null"]}}}, False, id="type-list-without-object"
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"x": {"$ref": "#/x-bundled/Nested"}},
                "x-bundled": {"Nested": {"type": "object", "properties": {"y": {"type": "string"}}}},
            },
            True,
            id="ref-property-with-bundle-splice",
        ),
    ],
)
def test_schema_has_nested_object_properties_detection(schema, expected):
    assert _schema_has_nested_object_properties(schema, ref_siblings_apply=False) is expected


def querystring_operation(ctx, content, *, required):
    return ctx.openapi.load_operation(
        "GET /teapot",
        {
            "parameters": [{"name": "ignored", "in": "querystring", "required": required, "content": content}],
        },
        version="3.2.0",
    )


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            {"application/x-www-form-urlencoded": {"schema": {"type": "string", "enum": ["a=1&b=2"]}}},
            {"", "a=1&b=2"},
            id="urlencoded-scalar",
        ),
        pytest.param(
            {"text/plain": {"schema": {"type": "string", "enum": ["hello world"]}}},
            {"", "hello%20world"},
            id="text-plain",
        ),
        pytest.param(
            {"application/x-www-form-urlencoded": {"schema": {"type": "string", "enum": ["?X=1?"]}}},
            {"", "X=1?"},
            id="urlencoded-scalar-leading-question-mark",
        ),
        pytest.param(
            {"text/plain": {"schema": {"type": "string", "enum": ["a/b"]}}},
            {"", "a%2Fb"},
            id="text-plain-slash",
        ),
    ],
)
def test_optional_querystring_is_omitted_or_sent_raw(ctx, content, expected):
    operation = querystring_operation(ctx, content, required=False)

    assert fuzzing_rendered(operation, prepared_query_string) == expected


_INLINE_NESTED_FILTER = {
    "type": "object",
    "properties": {
        "inner": {
            "type": "object",
            "properties": {"a": {"enum": ["x"]}},
            "required": ["a"],
            "additionalProperties": False,
        }
    },
    "required": ["inner"],
    "additionalProperties": False,
}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("schema", "style", "expected"),
    [
        pytest.param(
            {"$ref": "#/components/schemas/Filter"},
            "deepObject",
            "filter%5Binner%5D%5Ba%5D=x",
            id="recursive-ref-deepObject-nested",
        ),
        pytest.param(
            _INLINE_NESTED_FILTER,
            "deepObject",
            "filter%5Binner%5D%5Ba%5D=x",
            id="inline-deepObject-nested",
        ),
        pytest.param(
            _INLINE_NESTED_FILTER,
            "form",
            "inner%5Ba%5D=x",
            id="inline-form-nested",
        ),
        pytest.param(
            {"enum": [{"a": "x"}], "anyOf": [{"properties": {"a": {}}}]},
            "form",
            "a=x",
            id="untyped-anyOf-object-branch",
        ),
    ],
)
def test_query_object_serialization_styles(ctx, schema, style, expected):
    operation = ctx.openapi.load_operation(
        "GET /teapot",
        {
            "parameters": [{"name": "filter", "in": "query", "required": True, "style": style, "schema": schema}],
        },
        components={
            "schemas": {
                "Filter": {
                    "type": "object",
                    "properties": {
                        "inner": {
                            "type": "object",
                            "properties": {"a": {"enum": ["x"]}},
                            "required": ["a"],
                            "additionalProperties": False,
                        },
                        "next": {"$ref": "#/components/schemas/Filter"},
                    },
                    "required": ["inner"],
                    "maxProperties": 1,
                }
            }
        },
    )

    assert fuzzing_rendered(operation, prepared_query_string) == {expected}
