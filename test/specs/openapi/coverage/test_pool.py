import re

import pytest
from flask import jsonify, request

from schemathesis.config import SchemathesisConfig
from schemathesis.core.parameters import ParameterLocation
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.resources import PoolDraw
from schemathesis.specs.openapi.coverage._schema import OVERSIZED_STRING_LENGTH
from test.apps.fragments.handlers import null_name_lookup
from test.apps.fragments.schemas import null_name_responses
from test.specs.openapi.coverage.helpers import ALL_MODES, iter_cases
from test.utils import EventStream, always_suggest, objects_at

OVERSIZED = "a" * OVERSIZED_STRING_LENGTH


def _path_parameter(name, schema=None):
    return {"name": name, "in": "path", "required": True, "schema": schema or {"type": "string"}}


def _id_body(name, schema):
    return {
        "content": {
            "application/json": {"schema": {"type": "object", "required": [name], "properties": {name: schema}}}
        },
        "required": True,
    }


def _producer_consumer_paths(resource, id_type):
    # `POST /<resource>s` returns an `id`; `GET /<resource>s/{<resource>Id}` takes it back as a path parameter.
    name = resource.capitalize()
    return {
        f"/{resource}s": {
            "post": {
                "operationId": f"create{name}",
                "responses": {
                    "201": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"id": {"type": id_type}},
                                    "required": ["id"],
                                }
                            }
                        }
                    }
                },
            }
        },
        f"/{resource}s/{{{resource}Id}}": {
            "get": {
                "operationId": f"get{name}",
                "parameters": [_path_parameter(f"{resource}Id", {"type": id_type})],
                "responses": {"200": {"description": "OK"}},
            }
        },
    }


def _json_string_field(name):
    data = request.get_json(silent=True)
    value = data.get(name) if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def test_coverage_consumes_path_keyed_pool(cli, snapshot_cli, ctx):
    paths = {
        "/widgets/{widgetId}": {
            "post": {
                "operationId": "createWidget",
                "parameters": [_path_parameter("widgetId", {"type": "string", "format": "uuid"})],
                "responses": {"201": {"description": "Created"}},
            },
            "get": {
                "operationId": "getWidget",
                "parameters": [_path_parameter("widgetId", {"type": "string", "format": "uuid"})],
                "responses": null_name_responses(),
            },
        }
    }
    app = ctx.openapi.make_flask_app(paths)

    widgets: set[str] = set()

    @app.route("/widgets/<widget_id>", methods=["POST"])
    def create_widget(widget_id):
        widgets.add(widget_id)
        return "", 201

    @app.route("/widgets/<widget_id>", methods=["GET"])
    def get_widget(widget_id):
        return null_name_lookup(widgets, widget_id)

    assert cli.run_openapi_app(app, "--phases=coverage", "-c response_schema_conformance") == snapshot_cli


def test_coverage_param_mutation_preserves_nested_overlay_siblings(cli, ctx, snapshot_cli):
    # Nested overlay must keep generator-produced siblings (`note`) when the pool seeds a foreign-key leaf (`location_id`).
    paths = {
        "/locations": {
            "post": {
                "operationId": "createLocation",
                "responses": {
                    "201": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["id"],
                                    "properties": {"id": {"type": "integer"}},
                                }
                            }
                        }
                    }
                },
            }
        },
        "/departments": {
            "post": {
                "operationId": "createDepartment",
                "parameters": [ctx.openapi.parameter("header", "X-Required-Header", {"type": "string"})],
                "requestBody": ctx.openapi.request_body(
                    {
                        "type": "object",
                        "required": ["shipping"],
                        "properties": {
                            "shipping": {
                                "type": "object",
                                "required": ["note"],
                                "properties": {
                                    "location_id": {"type": "integer"},
                                    "note": {"type": "string"},
                                },
                            }
                        },
                    }
                ),
                "responses": {"201": {"description": "OK"}},
            }
        },
    }
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/locations", methods=["POST"])
    def locations():
        return jsonify({"id": 42}), 201

    @app.route("/departments", methods=["POST"])
    def departments():
        body = request.get_json(silent=True)
        shipping = body.get("shipping") if isinstance(body, dict) else None
        if not isinstance(shipping, dict) or not isinstance(shipping.get("note"), str):
            return ("", 422)
        return ("", 201)

    assert cli.run_openapi_app(app, "--phases=coverage", "--continue-on-failure") == snapshot_cli


def test_coverage_consumes_body_field_keyed_pool(cli, snapshot_cli, ctx):
    paths = {
        "/sessions": {
            "post": {
                "operationId": "createSession",
                "requestBody": _id_body("sessionId", {"type": "string", "format": "uuid"}),
                "responses": {"201": {"description": "Created"}},
            }
        },
        "/sessions/{sessionId}/events": {
            "post": {
                "operationId": "createEvent",
                "parameters": [_path_parameter("sessionId", {"type": "string", "format": "uuid"})],
                "requestBody": ctx.openapi.request_body(
                    {
                        "type": "object",
                        "required": ["sessionId", "kind"],
                        "properties": {
                            "sessionId": {"type": "string", "format": "uuid"},
                            "kind": {"type": "string"},
                        },
                    }
                ),
                "responses": null_name_responses(),
            }
        },
    }
    app = ctx.openapi.make_flask_app(paths)

    sessions: set[str] = set()

    @app.route("/sessions", methods=["POST"])
    def create_session():
        session_id = _json_string_field("sessionId")
        if session_id is None:
            return "", 400
        sessions.add(session_id)
        return "", 201

    @app.route("/sessions/<session_id>/events", methods=["POST"])
    def create_event(session_id):
        return null_name_lookup(sessions, session_id)

    assert cli.run_openapi_app(app, "--phases=coverage", "-c response_schema_conformance") == snapshot_cli


def test_coverage_consumes_pool_for_ref_body_property(cli, snapshot_cli, ctx):
    paths = {
        "/sessions": {
            "post": {
                "operationId": "createSession",
                "responses": {
                    "201": ctx.openapi.response({"$ref": "#/components/schemas/Session"}, description="Created")
                },
            }
        },
        "/events": {
            "post": {
                "operationId": "createEvent",
                "requestBody": _id_body("sessionId", {"$ref": "#/components/schemas/SessionId"}),
                "responses": null_name_responses(),
            }
        },
    }
    app = ctx.openapi.make_flask_app(
        paths,
        components={
            "schemas": {
                "SessionId": {"type": "string"},
                "Session": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            }
        },
    )

    sessions: set[str] = set()

    @app.route("/sessions", methods=["POST"])
    def create_session():
        session_id = f"session-{len(sessions)}"
        sessions.add(session_id)
        return jsonify({"id": session_id}), 201

    @app.route("/events", methods=["POST"])
    def create_event():
        return null_name_lookup(sessions, _json_string_field("sessionId"))

    assert cli.run_openapi_app(app, "--phases=coverage", "-c response_schema_conformance") == snapshot_cli


def test_coverage_correlates_nested_resource_pool_picks(cli, snapshot_cli, ctx):
    # Independent picks return (U2, R1) but R1's parent is U1; only correlation matches the planted pair.
    paths = {
        "/products": {
            "post": {
                "operationId": "createProduct",
                "requestBody": _id_body(
                    "productId", {"type": "string", "examples": ["alpha-product-7af3", "bravo-product-9c11"]}
                ),
                "responses": {"201": {"description": "Created"}},
            }
        },
        "/products/{productId}/reviews": {
            "post": {
                "operationId": "createReview",
                "parameters": [_path_parameter("productId")],
                "requestBody": _id_body("reviewId", {"type": "string", "examples": ["alpha-review-1234"]}),
                "responses": {"201": {"description": "Created"}},
            }
        },
        "/products/{productId}/reviews/{reviewId}": {
            "get": {
                "operationId": "getReview",
                "parameters": [_path_parameter("productId"), _path_parameter("reviewId")],
                "responses": null_name_responses(),
            }
        },
    }
    app = ctx.openapi.make_flask_app(paths)

    products: set[str] = set()
    reviews: set[tuple[str, str]] = set()

    @app.route("/products", methods=["POST"])
    def create_product():
        product_id = _json_string_field("productId")
        if product_id is None:
            return "", 400
        products.add(product_id)
        return "", 201

    @app.route("/products/<product_id>/reviews", methods=["POST"])
    def create_review(product_id):
        if product_id not in products:
            return "", 404
        review_id = _json_string_field("reviewId")
        if review_id is None:
            return "", 400
        reviews.add((product_id, review_id))
        return "", 201

    @app.route("/products/<product_id>/reviews/<review_id>", methods=["GET"])
    def get_review(product_id, review_id):
        return null_name_lookup(reviews, (product_id, review_id))

    assert cli.run_openapi_app(app, "--phases=coverage", "-c response_schema_conformance") == snapshot_cli


def test_coverage_negative_does_not_pollute_pool_with_invalid_values(cli, snapshot_cli, ctx):
    # A permissive endpoint's negative mutations must not seed the pool with values a strict endpoint would later reject.
    paths = {
        "/payments": {
            "post": {
                "operationId": "createPayment",
                "requestBody": _id_body("customerId", {"type": "string"}),
                "responses": {"200": {"description": "OK"}, "400": {"description": "Bad request"}},
            }
        },
        "/audit": {
            "post": {
                "operationId": "createAuditEntry",
                "requestBody": _id_body("customerId", {"type": "string"}),
                "responses": {"200": {"description": "OK"}},
            }
        },
        "/customers/{customerId}": {
            "get": {
                "operationId": "getCustomer",
                "parameters": [_path_parameter("customerId")],
                "responses": {"200": {"description": "OK"}},
            }
        },
    }
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/payments", methods=["POST"])
    def payments():
        if _json_string_field("customerId") is None:
            return "", 400
        return "", 200

    @app.route("/audit", methods=["POST"])
    def audit():
        return "", 200

    @app.route("/customers/<customer_id>", methods=["GET"])
    def get_customer(customer_id):
        return "", 200

    assert cli.run_openapi_app(app, "--phases=coverage", "-c positive_data_acceptance") == snapshot_cli


def test_coverage_pool_overlay_respects_stricter_destination_constraints(cli, snapshot_cli, ctx):
    # A loose endpoint contributes a value valid only for itself; a stricter consumer must not adopt it.
    paths = {
        "/clients": {
            "post": {
                "operationId": "createClient",
                "requestBody": _id_body("clientId", {"type": "string"}),
                "responses": {"200": {"description": "OK"}},
            }
        },
        "/identity-providers": {
            "put": {
                "operationId": "putIdentityProvider",
                "requestBody": _id_body("clientId", {"type": "string", "minLength": 1}),
                "responses": {"200": {"description": "OK"}, "400": {"description": "Bad request"}},
            }
        },
        "/clients/{clientId}": {
            "get": {
                "operationId": "getClient",
                "parameters": [_path_parameter("clientId")],
                "responses": {"200": {"description": "OK"}},
            }
        },
    }
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/clients", methods=["POST"])
    def create_client():
        return "", 200

    @app.route("/identity-providers", methods=["PUT"])
    def put_identity_provider():
        if not _json_string_field("clientId"):
            return "", 400
        return "", 200

    @app.route("/clients/<client_id>", methods=["GET"])
    def get_client(client_id):
        return "", 200

    assert cli.run_openapi_app(app, "--phases=coverage", "-c positive_data_acceptance") == snapshot_cli


def test_coverage_pool_overlay_respects_destination_format(cli, snapshot_cli, ctx):
    # A producer without `format` caps `txnId` at 5 chars, so its values never fit the consumer's `format: uuid`.
    paths = {
        "/a-create": {
            "post": {
                "operationId": "createSession",
                "requestBody": _id_body("txnId", {"type": "string", "maxLength": 5}),
                "responses": {"200": {"description": "OK"}},
            }
        },
        "/z-confirm": {
            "post": {
                "operationId": "confirmAuth",
                "requestBody": _id_body("txnId", {"type": "string", "format": "uuid"}),
                "responses": {"200": {"description": "OK"}, "400": {"description": "Bad request"}},
            }
        },
        "/sessions/{txnId}": {
            "get": {
                "operationId": "getSession",
                "parameters": [_path_parameter("txnId")],
                "responses": {"200": {"description": "OK"}},
            }
        },
    }
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/a-create", methods=["POST"])
    def create_session():
        return "", 200

    @app.route("/z-confirm", methods=["POST"])
    def confirm_auth():
        txn_id = _json_string_field("txnId")
        if txn_id is None or not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", txn_id
        ):
            return "", 400
        return "", 200

    @app.route("/sessions/<txn_id>", methods=["GET"])
    def get_session(txn_id):
        return "", 200

    assert cli.run_openapi_app(app, "--phases=coverage", "-c positive_data_acceptance") == snapshot_cli


def _id_producer(path, resource, id_schema):
    # `POST <path>` returns an `id`, which the pool offers to `<resource>_id` slots elsewhere.
    return {
        path: {
            "post": {
                "operationId": f"create{resource}",
                "responses": {
                    "201": {
                        "description": "Created",
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": {"id": id_schema}, "required": ["id"]}
                            }
                        },
                    }
                },
            }
        }
    }


def _body_consumer(body_schema):
    return {
        "/foo": {
            "post": {
                "requestBody": {"content": {"application/json": {"schema": body_schema}}, "required": True},
                "responses": {"200": {"description": "OK"}},
            }
        }
    }


def test_coverage_pool_overlays_reach_top_level_and_nested_body_slots(ctx):
    # A pooled value the property schema rejects must not displace generated ones.
    schema = ctx.openapi.load_schema(
        {
            **_id_producer("/users", "User", {"type": "string"}),
            **_id_producer("/orders", "Order", {"type": "string"}),
            **_id_producer("/locations", "Location", {"type": "string"}),
            **_id_producer("/priorities", "Priority", {"type": "string"}),
            **_body_consumer(
                {
                    "type": "object",
                    "properties": {
                        "user_id": {"type": "string"},
                        "order_id": {"type": "integer"},
                        "shipping": {
                            "type": "object",
                            "properties": {"location_id": {"type": "string"}, "priority_id": {"type": "integer"}},
                        },
                    },
                    "required": ["user_id", "shipping"],
                }
            ),
        }
    )
    data_source = schema.create_extra_data_source()
    for operation, value in (
        ("POST /users", "pooled-user"),
        ("POST /orders", "not-an-integer"),
        ("POST /locations", "loc-7"),
        ("POST /priorities", "not-an-integer"),
    ):
        data_source.repository.record_response(operation=operation, status_code=201, payload={"id": value})

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    bodies = [case.body for case in cases if isinstance(case.body, dict)]
    assert any(body.get("user_id") == "pooled-user" for body in bodies), bodies
    assert any(
        isinstance(body.get("shipping"), dict) and body["shipping"].get("location_id") == "loc-7" for body in bodies
    ), bodies
    assert all(body.get("order_id") != "not-an-integer" for body in bodies), bodies
    assert all(
        not isinstance(body.get("shipping"), dict) or body["shipping"].get("priority_id") != "not-an-integer"
        for body in bodies
    ), bodies


def test_coverage_pool_overlay_dict_value_with_undeclared_keys(ctx):
    address = {"type": "object", "properties": {"city": {"type": "string"}}}
    schema = ctx.openapi.load_schema(
        {
            **_id_producer("/addresses", "Address", address),
            **_body_consumer({"type": "object", "properties": {"address_id": address}}),
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(
        operation="POST /addresses", status_code=201, payload={"id": {"city": "London", "country": "UK"}}
    )

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    assert [case.body for case in cases] == [
        {"address_id": {"city": "London", "country": "UK"}},
        {},
        {"address_id": {"city": "London"}},
        {"address_id": {}},
        {"address_id": {"city": OVERSIZED, "country": "UK"}},
    ]


_SHIPPING = {
    "type": "object",
    "properties": {"location_id": {"type": "integer"}, "note": {"type": "string"}},
    "required": ["note"],
}
_SHIPPING_REF = {"$ref": "#/components/schemas/Shipping"}


@pytest.mark.parametrize(
    ("shipping", "path", "body"),
    [
        (_SHIPPING_REF, ("shipping",), {"$ref": "#/components/schemas/Department"}),
        (_SHIPPING_REF, ("shipping",), None),
        ({"type": "array", "minItems": 1, "items": _SHIPPING}, ("shipping", "*"), None),
        ({"type": "array", "minItems": 1, "items": _SHIPPING_REF}, ("shipping", "*"), None),
        ({"$ref": "#/components/schemas/Shipments"}, ("shipping", "*"), None),
        (
            {
                "type": "object",
                "required": ["parts"],
                "properties": {"parts": {"type": "array", "minItems": 1, "items": _SHIPPING_REF}},
            },
            ("shipping", "parts", "*"),
            None,
        ),
    ],
    ids=["ref-body", "ref-object", "array", "array-of-refs", "ref-to-array", "array-in-object"],
)
def test_coverage_pool_overlay_reaches_nested_body_fields(ctx, shipping, path, body):
    department = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "shipping": shipping},
        "required": ["shipping"],
    }
    schema = ctx.openapi.load_schema(
        {**_id_producer("/locations", "Location", {"type": "integer"}), **_body_consumer(body or department)},
        components={
            "schemas": {
                "Department": department,
                "Shipping": _SHIPPING,
                "Shipments": {"type": "array", "minItems": 1, "items": _SHIPPING_REF},
            }
        },
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": 7340001})

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    hits = []
    for case in cases:
        objects = objects_at(case.body, path)
        landed = [item.get("location_id") == 7340001 for item in objects]
        assert all(landed) or not any(landed), f"Pool value reached only some array items: {objects!r}"
        if objects and all(landed):
            hits.append(case)
            assert all("note" in item for item in objects), f"Overlay dropped the generated `note`: {objects!r}"
            assert [draw.resource_name for draw in case.meta.pool_draws] == ["Location"]
    assert hits, [case.body for case in cases]


@pytest.mark.parametrize("name", ["²", "2024"], ids=["non-ascii-digit", "ascii-digits"])
def test_coverage_pool_overlay_reaches_field_under_digit_named_property(ctx, name):
    schema = ctx.openapi.load_schema(
        {
            **_id_producer("/locations", "Location", {"type": "integer"}),
            **_body_consumer(
                {
                    "type": "object",
                    "required": [name],
                    "properties": {
                        name: {
                            "type": "object",
                            "required": ["location_id"],
                            "properties": {"location_id": {"type": "integer"}},
                        }
                    },
                }
            ),
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": 7340001})

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    assert [case.body for case in cases] == [{name: {"location_id": 7340001}}, {name: {"location_id": 2**63}}]


def test_coverage_pool_overlay_prefers_captured_object_over_its_captured_fields(ctx):
    address = {"type": "object", "properties": {"location_id": {"type": "integer"}}}
    schema = ctx.openapi.load_schema(
        {
            **_id_producer("/locations", "Location", {"type": "integer"}),
            **_id_producer("/addresses", "Address", address),
            **_body_consumer({"type": "object", "properties": {"address_id": address, "billing": address}}),
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": 7340001})
    data_source.repository.record_response(
        operation="POST /addresses", status_code=201, payload={"id": {"location_id": 5550001}}
    )

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    billing = {"location_id": 7340001}
    assert [case.body for case in cases] == [
        {"address_id": {"location_id": 5550001}, "billing": billing},
        {"address_id": {"location_id": 5550001}},
        {"billing": billing},
        {},
        {"address_id": {}, "billing": billing},
        {"address_id": {"location_id": 2**63}, "billing": billing},
        {"address_id": {"location_id": 5550001}, "billing": {}},
        {"address_id": {"location_id": 5550001}, "billing": {"location_id": 2**63}},
    ]


@pytest.mark.parametrize(
    ("version", "body", "expected"),
    [
        (
            "3.1.0",
            {
                "type": "object",
                "properties": {"shipping": {"$ref": "#/components/schemas/Shipping", "type": "object"}},
            },
            [{"shipping": {"location_id": 0}}, {}, {"shipping": {}}, {"shipping": {"location_id": 2**63}}],
        ),
        (
            "3.0.2",
            {
                "type": "object",
                "properties": {
                    "shipping": {"type": "object", "properties": {"location_id": {"type": "integer", "example": 42}}}
                },
            },
            [{"shipping": {"location_id": 42}}, {}, {"shipping": {}}, {"shipping": {"location_id": 2**63}}],
        ),
        (
            "3.0.2",
            {
                "type": "object",
                "properties": {
                    "shipping": {
                        "allOf": [
                            {
                                "type": "object",
                                "properties": {
                                    "parts": {
                                        "type": "array",
                                        "minItems": 1,
                                        "items": {"type": "object", "properties": {"location_id": {"type": "integer"}}},
                                    }
                                },
                            }
                        ]
                    }
                },
            },
            [
                {"shipping": {"parts": [{"location_id": 0}]}},
                {},
                {"shipping": {}},
                {"shipping": {"parts": [{}, {}]}},
                {"shipping": {"parts": [{}]}},
                {"shipping": {"parts": [{"location_id": 2**63}]}},
            ],
        ),
    ],
    ids=["ref-with-clashing-sibling", "nested-declared-example", "field-inside-all-of"],
)
def test_coverage_pool_overlay_leaves_fields_it_cannot_fill(ctx, version, body, expected):
    schema = ctx.openapi.load_schema(
        {**_id_producer("/locations", "Location", {"type": "integer"}), **_body_consumer(body)},
        version=version,
        components={"schemas": {"Shipping": {"type": "object", "properties": {"location_id": {"type": "integer"}}}}},
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": 7340001})

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    assert [case.body for case in cases] == expected


def test_coverage_pool_overlay_reaches_top_level_field_of_ref_body(ctx):
    schema = ctx.openapi.load_schema(
        {
            **_id_producer("/locations", "Location", {"type": "integer"}),
            **_body_consumer({"$ref": "#/components/schemas/Department"}),
        },
        components={
            "schemas": {
                "Department": {
                    "type": "object",
                    "properties": {"location_id": {"type": "integer"}, "note": {"$ref": "#/components/schemas/Note"}},
                    "required": ["location_id"],
                },
                "Note": {"type": "string"},
            }
        },
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": 7340001})

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    assert [case.body["location_id"] for case in cases] == [7340001, 7340001, 2**63, 7340001]


def test_coverage_pool_draws_multi_slot_correlated(ctx):
    # Both path params draw from the post-creating operation: its `id` and the `userId` captured as context.
    user_schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    }
    post_schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "userId": {"type": "string"}},
        "required": ["id", "userId"],
    }
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "responses": {"201": {"content": {"application/json": {"schema": user_schema}}}},
                }
            },
            "/users/{userId}/posts": {
                "post": {
                    "operationId": "createPost",
                    "parameters": [_path_parameter("userId")],
                    "responses": {"201": {"content": {"application/json": {"schema": post_schema}}}},
                }
            },
            "/users/{userId}/posts/{postId}": {
                "get": {
                    "operationId": "getPost",
                    "parameters": [_path_parameter("userId"), _path_parameter("postId")],
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(
        operation="POST /users/{userId}/posts",
        status_code=201,
        payload={"id": "post-7", "userId": "user-1"},
        context={"userId": "user-1"},
        referenced=frozenset({"user-1"}),
    )

    consumer = schema["/users/{userId}/posts/{postId}"]["GET"]
    cases = iter_cases(consumer, GenerationMode.POSITIVE, extra_data_source=data_source)
    assert cases
    expected_source = "POST /users/{userId}/posts"
    assert {d.parameter_name: d for d in cases[0].meta.pool_draws} == {
        "userId": PoolDraw(
            location=ParameterLocation.PATH.value,
            parameter_name="userId",
            resource_name="User",
            resource_field="id",
            source_operation=expected_source,
            source_status=201,
            source_input=True,
        ),
        "postId": PoolDraw(
            location=ParameterLocation.PATH.value,
            parameter_name="postId",
            resource_name="Post",
            resource_field="id",
            source_operation=expected_source,
            source_status=201,
        ),
    }


def test_coverage_attaches_pool_draws_to_consumer_cases(ctx):
    # POST captures `id`; coverage cases for GET /albums/{id} record that their value came from POST via the pool.
    user_schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
        "required": ["id", "name"],
    }
    schema = ctx.openapi.load_schema(
        {
            "/albums": {
                "post": {
                    "operationId": "createAlbum",
                    "responses": {"201": ctx.openapi.response(user_schema, description="Created")},
                }
            },
            "/albums/{albumId}": {
                "get": {
                    "operationId": "getAlbum",
                    "parameters": [_path_parameter("albumId")],
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(
        operation="POST /albums", status_code=201, payload={"id": "alb-42", "name": "First"}
    )

    consumer = schema["/albums/{albumId}"]["GET"]
    cases = iter_cases(consumer, GenerationMode.POSITIVE, extra_data_source=data_source)
    assert cases, "expected at least one coverage case for the consumer operation"
    assert cases[0].meta.pool_draws == (
        PoolDraw(
            location=ParameterLocation.PATH.value,
            parameter_name="albumId",
            resource_name="Album",
            resource_field="id",
            source_operation="POST /albums",
            source_status=201,
        ),
    )


def test_pool_inventory_respects_operation_filters(ctx):
    # Filtered-out operations must not count as missing producers/consumers in the inventory.
    schema = ctx.openapi.load_schema(
        {**_producer_consumer_paths("item", "string"), **_producer_consumer_paths("widget", "string")}
    )
    full_inventory = schema._measure_statistic().resource_pool
    assert set(full_inventory.producer_labels) == {"POST /items", "POST /widgets"}
    assert set(full_inventory.consumer_labels) == {"GET /items/{itemId}", "GET /widgets/{widgetId}"}

    filtered = schema.include(path_regex="/items")._measure_statistic().resource_pool
    assert filtered.producer_labels == ["POST /items"]
    assert filtered.consumer_labels == ["GET /items/{itemId}"]
    assert filtered.resources == 1


def test_coverage_pool_draws_survive_numeric_id_serialization(ctx):
    # The pooled integer id reaches the wire as `"42"` but the draw still attributes to the integer producer.
    schema = ctx.openapi.load_schema(_producer_consumer_paths("item", "integer"))
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": 42})

    consumer = schema["/items/{itemId}"]["GET"]
    cases = iter_cases(consumer, GenerationMode.POSITIVE, extra_data_source=data_source)
    assert cases
    assert cases[0].meta.pool_draws == (
        PoolDraw(
            location=ParameterLocation.PATH.value,
            parameter_name="itemId",
            resource_name="Item",
            resource_field="id",
            source_operation="POST /items",
            source_status=201,
        ),
    )


def _album_schema(ctx, parameter_schema, config=None):
    return ctx.openapi.load_schema(
        {
            "/albums": {
                "post": {
                    "operationId": "createAlbum",
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {"id": {"type": "string"}},
                                "required": ["id"],
                            },
                            description="Created",
                        )
                    },
                }
            },
            "/albums/{albumId}": {
                "get": {
                    "operationId": "getAlbum",
                    "parameters": [_path_parameter("albumId", parameter_schema)],
                }
            },
        },
        config=None if config is None else SchemathesisConfig.from_dict(config),
    )


# A declared value is often a placeholder the API does not know; the captured id is what reaches real logic.
@pytest.mark.parametrize(
    "declared",
    [{"example": "album-1"}, {"default": "album-1"}, {"examples": ["album-1", "alb-42"]}],
    ids=["example", "default", "examples"],
)
def test_coverage_prefers_captured_value_over_declared_value(ctx, declared):
    schema = _album_schema(ctx, {"type": "string", **declared})
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /albums", status_code=201, payload={"id": "alb-42"})

    cases = iter_cases(schema["/albums/{albumId}"]["GET"], GenerationMode.POSITIVE, extra_data_source=data_source)

    assert [case.path_parameters["albumId"] for case in cases] == ["alb-42", "album-1"]


@pytest.mark.parametrize(
    ("captured", "expected"),
    [("b", ["b", "a", "c"]), ("not-listed", ["a", "b", "c"])],
    ids=["allowed", "outside-enum"],
)
def test_coverage_uses_captured_value_only_when_schema_allows_it(ctx, captured, expected):
    schema = _album_schema(ctx, {"type": "string", "enum": ["a", "b", "c"]})
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /albums", status_code=201, payload={"id": captured})

    cases = iter_cases(schema["/albums/{albumId}"]["GET"], GenerationMode.POSITIVE, extra_data_source=data_source)

    assert [case.path_parameters["albumId"] for case in cases] == expected


ALBUM_IDS = {"albums": {"values": ["not-listed", "b"]}}


@pytest.mark.parametrize(
    ("config", "captured", "expected"),
    [
        ({"dictionaries": ALBUM_IDS, "parameters": {"path.albumId": {"dictionary": "albums"}}}, None, ["b", "a", "c"]),
        (
            {"dictionaries": ALBUM_IDS, "parameters": {"path.albumId": {"dictionary": "albums", "probability": 0.3}}},
            "c",
            ["b", "a", "c"],
        ),
        (
            {
                "dictionaries": ALBUM_IDS,
                "operations": [
                    {"include-name": "GET /albums/{albumId}", "parameters": {"albumId": {"dictionary": "albums"}}}
                ],
            },
            None,
            ["b", "a", "c"],
        ),
        (
            {
                "dictionaries": ALBUM_IDS,
                "generation": {"dictionaries": {"string": {"dictionary": "albums", "probability": 1.0}}},
            },
            None,
            ["a", "b", "c"],
        ),
    ],
    ids=["first-valid-entry", "wins-over-captured", "operation-binding", "type-wide"],
)
def test_coverage_leads_with_dictionary_value(ctx, config, captured, expected):
    schema = _album_schema(ctx, {"type": "string", "enum": ["a", "b", "c"]}, config)
    data_source = schema.create_extra_data_source()
    if captured is not None:
        data_source.repository.record_response(operation="POST /albums", status_code=201, payload={"id": captured})

    cases = iter_cases(schema["/albums/{albumId}"]["GET"], GenerationMode.POSITIVE, extra_data_source=data_source)

    assert [case.path_parameters["albumId"] for case in cases] == expected


def test_coverage_ignores_suggested_values(ctx):
    schema = _album_schema(ctx, {"type": "string", "enum": ["a", "b", "c"]}, {"dictionaries": ALBUM_IDS})
    operation = schema["/albums/{albumId}"]["GET"]
    always_suggest(operation, {"const": "b"}, parameter="path.albumId")

    assert [case.path_parameters["albumId"] for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        "a",
        "b",
        "c",
    ]


def _order_operation(ctx, config=None):
    return ctx.openapi.load_operation(
        "POST /users/{userId}/orders",
        {
            "parameters": [
                _path_parameter("userId", {"type": "integer", "minimum": 1}),
                {"name": "limit", "in": "query", "required": True, "schema": {"type": "integer", "minimum": 1}},
            ],
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "required": ["owner"],
                    "properties": {
                        "owner": {
                            "type": "object",
                            "required": ["id"],
                            "properties": {"id": {"type": "string", "minLength": 3}},
                        }
                    },
                }
            ),
        },
        config=None if config is None else SchemathesisConfig.from_dict(config),
    )


ORDER_BINDINGS = {
    "dictionaries": {"user_ids": {"values": [0, 42]}, "owners": {"values": ["x", "owner-7"]}},
    "parameters": {"path.userId": {"dictionary": "user_ids"}, "body.owner.id": {"dictionary": "owners"}},
}


def test_coverage_baseline_includes_dictionary_values(ctx):
    cases = iter_cases(_order_operation(ctx, ORDER_BINDINGS), GenerationMode.POSITIVE)

    assert (cases[0].path_parameters, cases[0].body) == ({"userId": "42"}, {"owner": {"id": "owner-7"}})


def _tagged_item_operation(ctx, config=None):
    return ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "required": ["name", "tags"],
                    "properties": {
                        "name": {"type": "string", "minLength": 3},
                        "tags": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 3}},
                    },
                }
            )
        },
        config=None if config is None else SchemathesisConfig.from_dict(config),
    )


@pytest.mark.parametrize(
    "config",
    [
        {"dictionaries": {"tags": {"values": ["tag-1"]}}, "parameters": {"body.tags[*]": {"dictionary": "tags"}}},
        {"dictionaries": {"names": {"values": ["x"]}}, "parameters": {"body.name": {"dictionary": "names"}}},
    ],
    ids=["array-items", "no-valid-entry"],
)
def test_coverage_baseline_keeps_schema_values_for_unusable_body_bindings(ctx, config):
    baseline = iter_cases(_tagged_item_operation(ctx), GenerationMode.POSITIVE)
    cases = iter_cases(_tagged_item_operation(ctx, config), GenerationMode.POSITIVE)

    assert cases[0].body == baseline[0].body


def _negative_values(cases):
    return [
        case.path_parameters["userId"]
        for case in cases
        if case.meta.generation.mode == GenerationMode.NEGATIVE
        and case.meta.phase.data.parameter_location == ParameterLocation.PATH
    ]


# Malformed IDs still come from the schema, while cases that break another parameter reach the handler.
def test_coverage_negatives_keep_schema_values_with_dictionary_bindings(ctx):
    baseline = iter_cases(_order_operation(ctx), *ALL_MODES)
    cases = iter_cases(_order_operation(ctx, ORDER_BINDINGS), *ALL_MODES)

    assert _negative_values(cases) == _negative_values(baseline) != []
    limit_cases = [
        case
        for case in cases
        if case.meta.generation.mode == GenerationMode.NEGATIVE and case.meta.phase.data.parameter == "limit"
    ]
    assert limit_cases
    assert {case.path_parameters["userId"] for case in limit_cases} == {"42"}


# The lowest parent has no children, so taking each binding's first entry would pair a child with the wrong parent.
def test_coverage_pairs_parent_and_child_dictionary_values(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/parents": {"get": {"responses": {"200": {"description": "OK"}}}},
            "/parents/{parentId}/children": {
                "get": {"parameters": [_path_parameter("parentId")], "responses": {"200": {"description": "OK"}}}
            },
            "/parents/{parentId}/children/{childId}": {
                "get": {
                    "parameters": [_path_parameter("parentId"), _path_parameter("childId")],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )
    children = {"p1": [], "p2": ["c2"]}

    @app.route("/parents", methods=["GET"])
    def list_parents():
        return jsonify({"data": [{"id": parent} for parent in children]})

    @app.route("/parents/<parent_id>/children", methods=["GET"])
    def list_children(parent_id):
        return jsonify({"data": [{"id": child} for child in children[parent_id]]})

    config = {
        "dictionaries": {
            "parents": {"from-operation": "GET /parents", "pointer": "/data/*/id"},
            "children": {
                "from-operation": "GET /parents/{parentId}/children",
                "pointer": "/data/*/id",
                "parameters": {"path.parentId": {"dictionary": "parents"}},
            },
        },
        "parameters": {"path.parentId": {"dictionary": "parents"}, "path.childId": {"dictionary": "children"}},
    }
    schema = ctx.openapi.load_app_schema(app, config=SchemathesisConfig.from_dict(config))
    # The schema has no examples, so only setup sends requests.
    EventStream(schema, phases=[PhaseName.EXAMPLES]).execute()

    cases = iter_cases(schema["/parents/{parentId}/children/{childId}"]["GET"], GenerationMode.POSITIVE)

    assert cases[0].path_parameters == {"parentId": "p2", "childId": "c2"}


def _album_with_response_example(ctx):
    return ctx.openapi.load_schema(
        {
            "/albums": {
                "post": {
                    "operationId": "createAlbum",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "string"}},
                                        "required": ["id"],
                                    },
                                    "example": {"id": "album-from-example"},
                                }
                            },
                        }
                    },
                }
            },
            "/albums/{albumId}": {
                "get": {
                    "operationId": "getAlbum",
                    "parameters": [_path_parameter("albumId")],
                }
            },
        }
    )


# Values from the spec's response examples only stand in until the API returns real ones.
def test_pool_prefers_live_values_over_response_examples(ctx):
    schema = _album_with_response_example(ctx)
    data_source = schema.create_extra_data_source()
    consumer = schema["/albums/{albumId}"]["GET"]
    assert data_source.pick_correlated_values(operation=consumer).values == {
        (ParameterLocation.PATH, "albumId"): "album-from-example"
    }

    data_source.repository.record_response(operation="POST /albums", status_code=201, payload={"id": "alb-42"})

    picks = [
        data_source.pick_correlated_values(operation=consumer).values[(ParameterLocation.PATH, "albumId")]
        for _ in range(20)
    ]
    assert picks.count("alb-42") > picks.count("album-from-example")


# A plausible id the API never issued still finds bugs, so spec examples keep coming up now and then.
def test_pool_keeps_drawing_response_examples_after_live_values(ctx):
    schema = _album_with_response_example(ctx)
    data_source = schema.create_extra_data_source()
    consumer = schema["/albums/{albumId}"]["GET"]
    data_source.repository.record_response(operation="POST /albums", status_code=201, payload={"id": "alb-42"})

    picks = {
        data_source.pick_correlated_values(operation=consumer).values[(ParameterLocation.PATH, "albumId")]
        for _ in range(20)
    }
    assert picks == {"alb-42", "album-from-example"}


def _array_response(item_schema):
    return {
        "200": {
            "description": "OK",
            "content": {"application/json": {"schema": {"type": "array", "items": item_schema}}},
        },
        "404": {"description": "Not found"},
    }


@pytest.mark.parametrize("phase", ["coverage", "fuzzing"])
@pytest.mark.parametrize("producer_parameter", ["id", "project_id"])
def test_pool_pairs_child_with_its_parent_across_parameter_names(cli, ctx, phase, producer_parameter):
    # Commits are listed under `{id}` but fetched under `{project_id}`; both name the same project.
    project = {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}
    commit = {"type": "object", "required": ["sha"], "properties": {"sha": {"type": "string"}}}
    app = ctx.openapi.make_flask_app(
        {
            "/projects": {"get": {"operationId": "listProjects", "responses": _array_response(project)}},
            f"/projects/{{{producer_parameter}}}/commits": {
                "get": {
                    "operationId": "listCommits",
                    "parameters": [_path_parameter(producer_parameter)],
                    "responses": _array_response(commit),
                }
            },
            "/projects/{project_id}/commits/{sha}": {
                "get": {
                    "operationId": "getCommit",
                    "parameters": [_path_parameter("project_id"), _path_parameter("sha")],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )
    commits = {str(project_id): [f"sha{project_id}x{index}" for index in range(3)] for project_id in range(1, 6)}
    owners = {sha: project_id for project_id, shas in commits.items() for sha in shas}
    pairs: list[tuple[str, str]] = []

    @app.route("/projects", methods=["GET"])
    def list_projects():
        return jsonify([{"id": project_id} for project_id in commits])

    @app.route("/projects/<project_id>/commits", methods=["GET"])
    def list_commits(project_id):
        if project_id not in commits:
            return "", 404
        return jsonify([{"sha": sha} for sha in commits[project_id]])

    @app.route("/projects/<project_id>/commits/<sha>", methods=["GET"])
    def get_commit(project_id, sha):
        if project_id in commits and sha in owners:
            pairs.append((project_id, sha))
        return ("", 200) if owners.get(sha) == project_id else ("", 404)

    cli.run_openapi_app(app, f"--phases={phase}", "--max-examples=10", "--seed=42", "-c not_a_server_error")
    assert [pair for pair in pairs if owners[pair[1]] != pair[0]] == []
    if phase == "fuzzing":
        assert len(set(pairs)) > 1, pairs
    else:
        assert pairs


def test_coverage_pool_overlay_reaches_every_item_of_whole_drawn_arrays(ctx):
    item = {
        "type": "object",
        "properties": {"location_id": {"type": "integer", "minimum": 1}, "name": {"type": "string", "minLength": 1}},
        "required": ["location_id", "name"],
        "additionalProperties": False,
    }
    schema = ctx.openapi.load_schema(
        {
            **_id_producer("/locations", "Location", {"type": "integer"}),
            **_body_consumer(
                {
                    "type": "object",
                    "properties": {"data": {"type": "array", "minItems": 1, "items": item}},
                    "required": ["data"],
                    "additionalProperties": False,
                }
            ),
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": 7340001})

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)
    assert [
        (case.meta.phase.data.description, [entry["location_id"] for entry in case.body["data"]]) for case in cases
    ] == [
        ("Valid object", [7340001]),
        ("Object with valid 'data' value: Near-boundary items array", [7340001, 7340001]),
        (
            "Object with valid 'data' value: Single-item array: Object with valid 'location_id' value: Minimum value",
            [1],
        ),
        (
            "Object with valid 'data' value: Single-item array: Object with valid 'location_id' value: "
            "Near-boundary number",
            [2],
        ),
        (
            "Object with valid 'data' value: Single-item array: Object with valid 'location_id' value: "
            "Number beyond common integer widths",
            [2**63],
        ),
        (
            "Object with valid 'data' value: Single-item array: Object with valid 'name' value: "
            "Near-boundary length string",
            [7340001],
        ),
        (
            "Object with valid 'data' value: Single-item array: Object with valid 'name' value: "
            "String longer than common implicit limits",
            [7340001],
        ),
    ]


def test_coverage_pool_falls_back_when_pinning_breaks_unique_items(ctx):
    item = {
        "type": "object",
        "properties": {"location_id": {"type": "integer"}},
        "required": ["location_id"],
        "additionalProperties": False,
    }
    body = {
        "type": "object",
        "properties": {"data": {"type": "array", "minItems": 2, "items": item, "uniqueItems": True}},
        "required": ["data"],
        "additionalProperties": False,
    }
    schema = ctx.openapi.load_schema(
        {**_id_producer("/locations", "Location", {"type": "integer"}), **_body_consumer(body)}
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": 7340001})

    cases = iter_cases(schema["/foo"]["POST"], GenerationMode.POSITIVE, extra_data_source=data_source)

    assert [(case.meta.phase.data.description, case.body) for case in cases] == [
        ("Valid object", {"data": [{"location_id": 0}, {"location_id": 1}]}),
        (
            "Object with valid 'data' value: Near-boundary items array",
            {"data": [{"location_id": 0}, {"location_id": 1}, {"location_id": -1}]},
        ),
    ]


def test_coverage_pool_skips_oversized_values_echoed_in_responses(cli, ctx):
    # Servers reject a URL containing the echoed oversized value before the handler sees it.
    product = {"type": "object", "required": ["productId"], "properties": {"productId": {"type": "string"}}}
    app = ctx.openapi.make_flask_app(
        {
            "/products": {
                "post": {
                    "operationId": "createProduct",
                    "requestBody": _id_body("productId", {"type": "string"}),
                    "responses": {"201": ctx.openapi.response(product, description="Created")},
                }
            },
            "/products/{productId}": {
                "get": {
                    "operationId": "getProduct",
                    "parameters": [_path_parameter("productId")],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )
    fetched: list[str] = []

    @app.route("/products", methods=["POST"])
    def create_product():
        product_id = _json_string_field("productId")
        if product_id is None:
            return "", 400
        return jsonify({"productId": product_id}), 201

    @app.route("/products/<product_id>", methods=["GET"])
    def get_product(product_id):
        fetched.append(product_id)
        return "", 404

    cli.run_openapi_app(app, "--phases=coverage", "-c not_a_server_error")
    assert fetched
