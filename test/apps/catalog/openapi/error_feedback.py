from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from itertools import count
from typing import Any

from fastapi import FastAPI, HTTPException
from flask import Flask, Response, jsonify, request
from pydantic import BaseModel, Field

from schemathesis.core.jsonschema import is_valid
from test.apps.builders import build_schema, flask_app, make_flask_app_from_schema
from test.apps.runtime import OpenAPIApp

_TOPIC_NAME = re.compile(r"^[a-zA-Z0-9._-]+$")
ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
STALE_DATES: tuple[str, str] = ("dd-MM-yyyy", "MM/dd/yyyy")
STALE_TOKENS: tuple[str, str] = ("NOT_A_UUID_1", "NOT_A_UUID_2")
_TOKEN_CONVERSION_ERROR = (
    "Method parameter 'token': Failed to convert value of type 'java.lang.String' to required type 'java.util.UUID'"
)

REQUIRED_FIELDS: tuple[str, ...] = ("email", "username", "password")


def _string_fields_body(
    properties: dict[str, object], *, required: list[str] | None = None, example: dict[str, str] | None = None
) -> dict[str, object]:
    # `POST /users` taking a JSON object; a 400 rejects the body, a 500 is the planted bug.
    schema: dict[str, object] = {"type": "object", "properties": properties}
    if required is not None:
        schema["required"] = required
    media_type: dict[str, object] = {"schema": schema}
    if example is not None:
        media_type["example"] = example
    return {
        "/users": {
            "post": {
                "requestBody": {"required": True, "content": {"application/json": media_type}},
                "responses": {"400": {"description": "Bad"}, "500": {"description": "Server Error"}},
            }
        }
    }


def _register_required_fields_handler(app: Flask) -> None:
    # Rejects a body with a blank email, username or password, and fails with a 500 otherwise.
    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"messages": ["Please provide Request Body in valid JSON format"]}), 400
        missing = [
            f"{name} - must not be blank"
            for name in REQUIRED_FIELDS
            if not isinstance(body.get(name), str) or not body[name].strip()
        ]
        if missing:
            return jsonify({"messages": missing}), 400
        return "", 500


def _planted_bug_properties() -> dict[str, object]:
    return {
        "name": {"type": "string"},
        "description": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "active": {"type": "boolean"},
    }


def planted_bug() -> OpenAPIApp:
    # 4xx required-fields gate hides a planted 500 until feedback fills the body.
    return flask_app(_string_fields_body(_planted_bug_properties()), _register_required_fields_handler)


def planted_bug_with_quiet_operation() -> OpenAPIApp:
    # `POST /users` teaches the parsers; `GET /health` never errors, so it learns nothing.
    spec = build_schema(
        {
            **_string_fields_body(_planted_bug_properties()),
            "/health": {
                "get": {
                    "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )
    app = make_flask_app_from_schema(spec)
    _register_required_fields_handler(app)

    @app.route("/health", methods=["GET"])
    def health() -> Any:
        return jsonify({"ok": True})

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def planted_bug_taught_by_examples() -> OpenAPIApp:
    # The declared example trips the 400 gate, so the parsers learn before the coverage pass generates.
    return flask_app(
        _string_fields_body(
            {"name": {"type": "string"}, "description": {"type": "string"}},
            example={"name": "", "description": ""},
        ),
        _register_required_fields_handler,
    )


def two_stage_planted_bug() -> OpenAPIApp:
    # The second constraint is only revealed once the first is satisfied, so one repeat cannot reach the bug.
    spec = build_schema(
        _string_fields_body(
            {"name": {"type": "string"}, "description": {"type": "string"}, "contact": {"type": "string"}}
        )
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"messages": ["Please provide Request Body in valid JSON format"]}), 400
        blank = [
            f"{name} - must not be blank"
            for name in ("name", "description")
            if not isinstance(body.get(name), str) or not body[name].strip()
        ]
        if blank:
            return jsonify({"messages": blank}), 400
        contact = body.get("contact")
        if not isinstance(contact, str) or "@" not in contact:
            return jsonify({"messages": ["contact - must be a well-formed email address"]}), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def nested_planted_bug() -> OpenAPIApp:
    # 400 gate keyed on a dotted path (`contact.email`); feedback must lift the bound onto the nested object.
    # `contact` is required, or most bodies skip it and the bug stays out of reach within `--max-examples=10`.
    spec = build_schema(
        {
            "/profiles": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "contact": {"type": "object", "properties": {}},
                                    },
                                    "required": ["contact"],
                                }
                            }
                        },
                    },
                    "responses": {
                        "201": {"description": "OK"},
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/profiles", methods=["POST"])
    def create_profile() -> Any:
        body = request.get_json(silent=True)
        contact = body.get("contact") if isinstance(body, dict) else None
        email = contact.get("email") if isinstance(contact, dict) else None
        # Whitespace-only values pass, so a `" "` drawn from a "must-not-be-blank" hint still reaches the planted 500.
        if not isinstance(email, str) or not email:
            return jsonify({"messages": ["contact.email - must not be blank"]}), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


SIZE_BOUNDED_FIELDS: tuple[tuple[str, int, int], ...] = (
    ("username", 3, 8),
    ("title", 5, 20),
    ("description", 10, 50),
)


def size_bound_planted_bug() -> OpenAPIApp:
    # Multiple bounded fields so observations cross the calibration threshold during coverage.
    spec = build_schema(
        _string_fields_body(
            {
                "username": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            required=[field for field, _, _ in SIZE_BOUNDED_FIELDS],
        )
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"messages": ["Please provide Request Body in valid JSON format"]}), 400
        issues = [
            f"{field} - size must be between {lo} and {hi}"
            for field, lo, hi in SIZE_BOUNDED_FIELDS
            if not isinstance(body.get(field), str) or not lo <= len(body[field]) <= hi
        ]
        if issues:
            return jsonify({"messages": issues}), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def malformed_content_type_rejection() -> OpenAPIApp:
    spec = build_schema(
        {
            "/items": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": {"name": {"type": "string"}}}
                            }
                        },
                    },
                    "responses": {"400": {"description": "Bad Request"}},
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/items", methods=["POST"])
    def create_item() -> Any:
        return Response(b"{}", status=400, content_type="a")

    return OpenAPIApp(spec=spec, server=app, kind="flask")


FORMAT_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("email", "email", "must be a well-formed email address"),
    ("website", "uri", "must be a valid URL"),
    ("token", "uuid", "must be a valid UUID"),
)


def format_planted_bug() -> OpenAPIApp:
    # Multiple format-bounded fields so observations cross the threshold during coverage.
    spec = build_schema(
        {
            "/users": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {field: {"type": "string"} for field, _, _ in FORMAT_FIELDS}
                                    | {"tags": {"type": "array", "items": {"type": "string"}}},
                                    "required": [field for field, _, _ in FORMAT_FIELDS],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"messages": ["Please provide Request Body in valid JSON format"]}), 400
        issues = [
            f"{field} - {message}"
            for field, format_name, message in FORMAT_FIELDS
            if not is_valid(body.get(field), {"type": "string", "format": format_name})
        ]
        if issues:
            return jsonify({"messages": issues}), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


NUMERIC_BOUNDED_FIELDS: tuple[tuple[str, str, float, str], ...] = (
    # field, message, server-bound, schema-type
    ("score", "must be greater than or equal to 0", 0.0, "integer"),
    ("rating", "must be less than or equal to 5", 5.0, "integer"),
    ("price", "must be greater than 0", 0.0, "number"),
)


def numeric_bound_planted_bug() -> OpenAPIApp:
    # Multiple bounded numeric fields so observations cross the threshold during coverage.
    spec = build_schema(
        {
            "/users": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "score": {"type": "integer"},
                                        "rating": {"type": "integer"},
                                        "price": {"type": "number"},
                                        "tags": {"type": "array", "items": {"type": "string"}},
                                    },
                                    "required": ["score", "rating", "price"],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"messages": ["Please provide Request Body in valid JSON format"]}), 400
        score = body.get("score")
        rating = body.get("rating")
        price = body.get("price")
        issues = []
        if not isinstance(score, int) or isinstance(score, bool) or score < 0:
            issues.append(f"score - {NUMERIC_BOUNDED_FIELDS[0][1]}")
        if not isinstance(rating, int) or isinstance(rating, bool) or rating > 5:
            issues.append(f"rating - {NUMERIC_BOUNDED_FIELDS[1][1]}")
        if not isinstance(price, (int, float)) or isinstance(price, bool) or price <= 0:
            issues.append(f"price - {NUMERIC_BOUNDED_FIELDS[2][1]}")
        if issues:
            return jsonify({"messages": issues}), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def positive_numeric_gate_planted_bug() -> OpenAPIApp:
    # Three positive-integer gates so observations cross the threshold during coverage.
    spec = build_schema(
        {
            "/cart": {
                "put": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "productId": {"type": "integer"},
                                        "quantity": {"type": "integer"},
                                        "warehouseId": {"type": "integer"},
                                        "tags": {"type": "array", "items": {"type": "string"}},
                                    },
                                    "required": ["productId", "quantity", "warehouseId"],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/cart", methods=["PUT"])
    def update_cart() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"message": "Argument validation error", "fieldErrors": []}), 400
        field_errors = []
        for name in ("productId", "quantity", "warehouseId"):
            value = body.get(name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                field_errors.append({"field": name, "message": "Value shall be a positive number"})
        if field_errors:
            return jsonify(
                {
                    "message": "Argument validation error",
                    "description": "uri=/cart",
                    "entityName": "cartItemDTO",
                    "fieldErrors": field_errors,
                }
            ), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def unrecognized_property_planted_bug() -> OpenAPIApp:
    # Body and query each contain a declared name the server rejects, plus three positive-integer gates, so the
    # planted 500 needs both property removal and numeric-bound adjustments.
    spec = build_schema(
        {
            "/cart": {
                "put": {
                    "parameters": [
                        {"name": "filter", "in": "query", "required": False, "schema": {"type": "string"}},
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "productId": {"type": "integer"},
                                        "quantity": {"type": "integer"},
                                        "warehouseId": {"type": "integer"},
                                        "tags": {"type": "array", "items": {"type": "string"}},
                                    },
                                    "required": ["productId", "quantity", "warehouseId"],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/cart", methods=["PUT"])
    def update_cart() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"message": "Argument validation error", "fieldErrors": []}), 400

        top_messages: list[str] = []
        field_errors: list[dict[str, str]] = []
        if "filter" in request.args:
            top_messages.append('parameter name "filter" is not allowed')
        if "tags" in body:
            top_messages.append("Unrecognized field: 'tags'")
        for name in ("productId", "quantity", "warehouseId"):
            value = body.get(name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                field_errors.append({"field": name, "message": "Value shall be a positive number"})

        if top_messages or field_errors:
            return jsonify(
                {
                    "message": "; ".join(top_messages) if top_messages else "Argument validation error",
                    "description": "uri=/cart",
                    "entityName": "cartItemDTO",
                    "fieldErrors": field_errors,
                }
            ), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


PATTERN_FIELDS: tuple[tuple[str, str], ...] = (
    ("code", "[A-Z]{2,5}"),
    ("ticker", "[A-Z]{3,4}"),
    ("zip_code", "[0-9]{5}"),
)


def pattern_planted_bug() -> OpenAPIApp:
    # Multiple `@Pattern`-bounded fields so observations cross the threshold during coverage.
    spec = build_schema(
        {
            "/users": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {field: {"type": "string"} for field, _ in PATTERN_FIELDS}
                                    | {"tags": {"type": "array", "items": {"type": "string"}}},
                                    "required": [field for field, _ in PATTERN_FIELDS],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"messages": ["Please provide Request Body in valid JSON format"]}), 400
        issues = [
            f'{field} - must match "{regex}"'
            for field, regex in PATTERN_FIELDS
            if not isinstance(body.get(field), str) or not re.fullmatch(regex, body[field])
        ]
        if issues:
            return jsonify({"messages": issues}), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


ZONELESS_DATE_TIME = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?$"

# One field per carrier key so observations for all three cross the threshold during coverage.
# Entries pair the Jackson type named in the message with the keywords a value must satisfy to be accepted.
JACKSON_TYPED_FIELDS: tuple[tuple[str, str, str, dict[str, str]], ...] = (
    ("hire_date", "java.time.LocalDate", "msg", {"format": "date"}),
    ("started_at", "java.time.LocalDateTime", "message", {"pattern": ZONELESS_DATE_TIME}),
    ("token", "java.util.UUID", "error", {"format": "uuid"}),
)


def _register_jackson_typed_handler(app: Flask) -> None:
    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"msg": "JSON parse error"}), 400
        envelope: dict[str, str] = {}
        for field, type_name, carrier_key, accepted in JACKSON_TYPED_FIELDS:
            value = body.get(field)
            if not is_valid(value, {"type": "string", **accepted}):
                envelope[carrier_key] = (
                    f"JSON parse error: Cannot deserialize value of type "
                    f'`{type_name}` from String "{value}" through reference chain: User["{field}"]'
                )
        if envelope:
            return jsonify(envelope), 400
        return "", 500


def jackson_typed_planted_bug() -> OpenAPIApp:
    # Multiple Jackson-typed fields so observations cross the threshold during coverage.
    return flask_app(
        {
            "/users": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {field: {"type": "string"} for field, _, _, _ in JACKSON_TYPED_FIELDS}
                                    | {"tags": {"type": "array", "items": {"type": "string"}}},
                                    "required": [field for field, _, _, _ in JACKSON_TYPED_FIELDS],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        },
        _register_jackson_typed_handler,
    )


def jackson_typed_planted_bug_ref_bundled() -> OpenAPIApp:
    # The body refers to `User`, which refers to `Address`; the loader bundles this two-hop chain into `x-bundled`,
    # the form real Spring specs take.
    address_schema = {"type": "object", "properties": {"street": {"type": "string"}}}
    user_schema = {
        "type": "object",
        "properties": {field: {"type": "string"} for field, _, _, _ in JACKSON_TYPED_FIELDS}
        | {"address": {"$ref": "#/components/schemas/Address"}},
        "required": [field for field, _, _, _ in JACKSON_TYPED_FIELDS],
    }
    return flask_app(
        {
            "/users": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}},
                    },
                    "responses": {"400": {"description": "Bad"}, "500": {"description": "Server Error"}},
                }
            }
        },
        _register_jackson_typed_handler,
        components={"schemas": {"User": user_schema, "Address": address_schema}},
    )


def _create_reservation_zoneless(value: object) -> Any:
    return _local_date_time_response(value, accepted=ZONELESS_DATE_TIME, reason=", unparsed text found at index 19")


def _create_reservation_spaced(value: object) -> Any:
    return _local_date_time_response(value, accepted=ZONELESS_DATE_TIME.replace("T", " "), reason=" at index 10")


def _create_reservation_day_first(value: object) -> Any:
    return _local_date_time_response(value, accepted=r"^\d{2}-\d{2}-\d{4}\d{2}:\d{2}:\d{2}$", reason=" at index 2")


def _local_date_time_response(value: object, *, accepted: str, reason: str) -> Any:
    if isinstance(value, str) and re.match(accepted, value):
        return "", 500
    message = (
        "JSON parse error: Cannot deserialize value of type `java.time.LocalDateTime` "
        f'from String "{value}": Failed to deserialize java.time.LocalDateTime: '
        f"(java.time.format.DateTimeParseException) Text '{value}' could not be parsed{reason}\n"
        ' at [Source: line: 1, column: 43] (through reference chain: Reservation["from"])'
    )
    return Response(message, status=400, content_type="text/plain")


def _create_reservation_midnight(value: object) -> Any:
    if is_valid(value, {"type": "string", "format": "date"}):
        return "", 500
    message = f"JSON parse error: Text '{value}T00:00:00' could not be parsed, unparsed text found at index 19"
    return jsonify({"message": message}), 400


def local_date_time_planted_bug() -> OpenAPIApp:
    # The schema declares `format: date-time`, whose values carry a zone that `LocalDateTime` refuses.
    return _reservations_app(_create_reservation_zoneless)


def spaced_local_date_time_planted_bug() -> OpenAPIApp:
    # `@JsonFormat(pattern = "yyyy-MM-dd HH:mm:ss")` never reaches the served schema.
    return _reservations_app(_create_reservation_spaced)


def day_first_date_time_planted_bug() -> OpenAPIApp:
    # `@JsonFormat(pattern = "dd-MM-yyyyHH:mm:ss")` never reaches the served schema.
    return _reservations_app(_create_reservation_day_first)


def midnight_appended_planted_bug() -> OpenAPIApp:
    # A custom deserializer turns a plain date into a date-time, so the served schema declares `date-time`.
    return _reservations_app(_create_reservation_midnight)


def _reservations_app(respond: Callable[[object], Any]) -> OpenAPIApp:
    def register(app: Flask) -> None:
        @app.route("/reservations", methods=["POST"])
        def create_reservation() -> Any:
            body = request.get_json(silent=True)
            return respond(body.get("from") if isinstance(body, dict) else None)

    return flask_app(
        {
            "/reservations": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"from": {"type": "string", "format": "date-time"}},
                                    "required": ["from"],
                                }
                            }
                        },
                    },
                    "responses": {"400": {"description": "Bad"}, "500": {"description": "Server Error"}},
                }
            }
        },
        register,
    )


def echo_unmarshal_type_planted_bug() -> OpenAPIApp:
    # The schema types `quantity` as a string while the Go struct decodes an integer; only Echo's bind error says so.
    spec = build_schema(
        {
            "/orders": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"quantity": {"type": "string"}},
                                    "required": ["quantity"],
                                }
                            }
                        },
                    },
                    "responses": {"400": {"description": "Bad"}, "500": {"description": "Server Error"}},
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/orders", methods=["POST"])
    def create_order() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"message": "Bad Request"}), 400
        quantity = body.get("quantity")
        if not isinstance(quantity, int) or isinstance(quantity, bool):
            got = "string" if isinstance(quantity, str) else "number"
            return jsonify(
                {"message": f"Unmarshal type error: expected=int, got={got}, field=quantity, offset=13"}
            ), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


_INT32_MIN = -2_147_483_648
_INT32_MAX = 2_147_483_647


def jackson_overflow_planted_bug() -> OpenAPIApp:
    spec = build_schema(
        {
            "/hospitals": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "properties": {
                                        # The example pins the overflow value coverage emits, so feedback
                                        # always sees the parser's bound and the snapshot stays stable.
                                        "quantity": {"type": "integer", "example": 10_000_000_000},
                                        # Optional, so coverage builds several positive objects and `quantity`
                                        # observations cross the threshold before fuzzing builds its strategy.
                                        "note": {"type": "string"},
                                    },
                                    "required": ["quantity"],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/hospitals", methods=["POST"])
    def create_hospital() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"msg": "JSON parse error"}), 400
        value = body.get("quantity")
        if isinstance(value, int) and not isinstance(value, bool) and not _INT32_MIN <= value <= _INT32_MAX:
            # A fixed placeholder keeps the snapshot stable; the parser regex accepts any non-paren content.
            return jsonify(
                {
                    "message": (
                        "JSON parse error: Numeric value (X) out of range of int; "
                        "nested exception is com.fasterxml.jackson.databind.JsonMappingException: "
                        "Numeric value (X) out of range of int "
                        '(through reference chain: HospitalDTO["quantity"])'
                    )
                }
            ), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


# One enum-typed field per carrier key so observations cross the threshold during coverage.
ENUM_TYPED_FIELDS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("user_type", "com.example.UserType", "msg", ("USER", "ADMIN")),
    ("status", "com.example.Status", "message", ("PENDING", "ACTIVE", "ARCHIVED")),
    ("priority", "com.example.Priority", "error", ("LOW", "HIGH")),
)


def jackson_enum_planted_bug() -> OpenAPIApp:
    spec = build_schema(
        {
            "/users": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {field: {"type": "string"} for field, _, _, _ in ENUM_TYPED_FIELDS}
                                    | {"tags": {"type": "array", "items": {"type": "string"}}},
                                    "required": [field for field, _, _, _ in ENUM_TYPED_FIELDS],
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"msg": "JSON parse error"}), 400
        envelope: dict[str, str] = {}
        for field, type_name, carrier_key, accepted in ENUM_TYPED_FIELDS:
            value = body.get(field)
            if value not in accepted:
                envelope[carrier_key] = (
                    f"JSON parse error: Cannot deserialize value of type "
                    f'`{type_name}` from String "{value}": '
                    f"not one of the values accepted for Enum class: [{', '.join(accepted)}] "
                    f'through reference chain: User["{field}"]'
                )
        if envelope:
            return jsonify(envelope), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


# Query parameters the server requires but the spec does not; Spring returns `MissingServletRequestParameterException`.
# Several, so observations cross the calibration threshold during coverage.
MISSING_QUERY_PARAMS: tuple[str, ...] = ("lat", "lon", "raioMaximo")


def missing_request_body_planted_bug() -> OpenAPIApp:
    # The spec marks the body optional; the server rejects a missing one with Spring's `Required request body is
    # missing`, so the planted 500 surfaces only when generation always sends a body.
    spec = build_schema(
        {
            "/api/v1/airports": {
                "post": {
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"name": {"type": "string"}},
                                }
                            }
                        },
                    },
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/api/v1/airports", methods=["POST"])
    def create_airport() -> Any:
        if not request.data:
            return jsonify(
                {
                    "time": "2026-05-05T10:00:00Z",
                    "httpStatus": "NOT_FOUND",
                    "header": "API ERROR",
                    "message": (
                        "Required request body is missing: public com.example.demo.common.model.dto.response."
                        "CustomResponse<java.lang.String> com.example.demo.flight.controller.AirportController."
                        "createAirport(com.example.demo.flight.model.dto.request.airport.CreateAirportRequest)"
                    ),
                    "isSuccess": False,
                }
            ), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def missing_query_param_planted_bug() -> OpenAPIApp:
    spec = build_schema(
        {
            "/v1/hospitais/maisProximo": {
                "get": {
                    "parameters": [
                        {"name": name, "in": "query", "schema": {"type": "number"}} for name in MISSING_QUERY_PARAMS
                    ],
                    "responses": {
                        "400": {"description": "Bad"},
                        "500": {"description": "Server Error"},
                    },
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/v1/hospitais/maisProximo", methods=["GET"])
    def find_nearest() -> Any:
        absent = [name for name in MISSING_QUERY_PARAMS if name not in request.args]
        if absent:
            return jsonify(
                {
                    "timestamp": "2026-05-01T01:00:40.560+0000",
                    "status": 400,
                    "error": "Bad Request",
                    "message": "; ".join(f"Required Double parameter '{name}' is not present" for name in absent),
                    "path": "/v1/hospitais/maisProximo",
                }
            ), 400
        return "", 500  # planted bug: surfaces once all three params are required.

    return OpenAPIApp(spec=spec, server=app, kind="flask")


class _PydanticUser(BaseModel):
    name: str = Field(min_length=3, max_length=8)
    code: str = Field(min_length=5, max_length=20)
    nickname: str = Field(min_length=10, max_length=50)
    # Optional, so coverage builds positive cases with and without it, and constraint observations cross the
    # calibration threshold before fuzzing builds its strategy.
    bio: str | None = None


# Constraint keywords removed from the served schema to mimic generator drift.
_DROPPED_KEYWORDS = (
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "pattern",
    "enum",
)


def _drop_constraints(node: object) -> None:
    if isinstance(node, dict):
        for keyword in _DROPPED_KEYWORDS:
            node.pop(keyword, None)
        for value in node.values():
            _drop_constraints(value)
    elif isinstance(node, list):
        for item in node:
            _drop_constraints(item)


def pydantic_planted_bug() -> OpenAPIApp:
    # Generator drift: the model enforces constraints the served schema drops (e.g. Pydantic 2.10 HttpUrl).
    app = FastAPI()

    @app.post("/users")
    def create(user: _PydanticUser) -> Any:
        raise HTTPException(500)

    original_openapi = app.openapi

    def drifted_openapi() -> dict:
        schema = original_openapi()
        _drop_constraints(schema.get("components", {}).get("schemas", {}))
        return schema

    app.openapi = drifted_openapi  # FastAPI overrides via attribute assignment
    return OpenAPIApp(spec=app.openapi(), server=app, kind="fastapi")


def _date_deserialize_error(value: object) -> dict[str, str]:
    return {
        "msg": (
            f"JSON parse error: Cannot deserialize value of type `java.time.LocalDateTime` "
            f'from String "{value}" through reference chain: Event["commitDate"]'
        )
    }


def _register_commit_date_handler(app: Flask, *, success_body: dict[str, str] | None = None) -> None:
    payload = success_body or {}

    @app.route("/events", methods=["POST"])
    def create_event() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"msg": "JSON parse error"}), 400
        value = body.get("commitDate")
        if not isinstance(value, str) or not ISO_DATETIME.match(value):
            return jsonify(_date_deserialize_error(value)), 400
        return (jsonify(payload), 200) if payload else ("", 200)


def _commit_date_body_schema(*, example: object | None = None, examples: dict[str, dict] | None = None) -> dict:
    media: dict[str, Any] = {
        "schema": {
            "type": "object",
            "required": ["commitDate"],
            "properties": {"commitDate": {"type": "string"}},
        }
    }
    if example is not None:
        media["schema"]["example"] = example
    if examples is not None:
        media["examples"] = examples
    return {"required": True, "content": {"application/json": media}}


def commit_date_with_example() -> OpenAPIApp:
    """POST /events whose body schema has one `dd-MM-yyyy` example that fails the date format the server enforces."""
    return flask_app(
        {
            "/events": {
                "post": {
                    "requestBody": _commit_date_body_schema(example={"commitDate": "dd-MM-yyyy"}),
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        },
        _register_commit_date_handler,
    )


def commit_date_with_property_example() -> OpenAPIApp:
    """POST /events whose `commitDate` property has a per-property `example` that fails the date format."""
    return flask_app(
        {
            "/events": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["commitDate"],
                                    "properties": {
                                        "commitDate": {"type": "string", "example": "dd-MM-yyyy"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        },
        _register_commit_date_handler,
    )


def commit_date_with_examples() -> OpenAPIApp:
    """POST /events with two named examples, both of which fail the server-side date format check."""
    return flask_app(
        {
            "/events": {
                "post": {
                    "requestBody": _commit_date_body_schema(
                        examples={
                            "alpha": {"value": {"commitDate": STALE_DATES[0]}},
                            "beta": {"value": {"commitDate": STALE_DATES[1]}},
                        }
                    ),
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        },
        _register_commit_date_handler,
    )


def commit_date_with_link() -> OpenAPIApp:
    """POST /events linked to GET /events/{eventId}; producer success returns `{id: evt-1}` for the consumer to follow."""
    spec = build_schema(
        {
            "/events": {
                "post": {
                    "requestBody": _commit_date_body_schema(),
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "GetEventById": {
                                    "operationId": "getEvent",
                                    "parameters": {"eventId": "$response.body#/id"},
                                }
                            },
                        },
                        "400": {"description": "Bad Request"},
                    },
                }
            },
            "/events/{eventId}": {
                "get": {
                    "operationId": "getEvent",
                    "parameters": [{"name": "eventId", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not Found"}},
                }
            },
        }
    )
    app = make_flask_app_from_schema(spec)
    _register_commit_date_handler(app, success_body={"id": "evt-1"})

    @app.route("/events/<event_id>", methods=["GET"])
    def get_event(event_id: str) -> Any:
        return "", 200

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def _register_token_handler(app: Flask) -> None:
    @app.route("/items", methods=["GET"])
    def items() -> Any:
        value = request.args.get("token", "")
        try:
            uuid.UUID(value)
        except (ValueError, AttributeError):
            return jsonify({"detail": _TOKEN_CONVERSION_ERROR}), 400
        return "", 200


def _token_query_param(*, example: object | None = None, examples: dict[str, dict] | None = None) -> dict:
    param: dict[str, Any] = {"name": "token", "in": "query", "required": True, "schema": {"type": "string"}}
    if example is not None:
        param["example"] = example
    if examples is not None:
        param["examples"] = examples
    return param


def token_with_example() -> OpenAPIApp:
    """GET /items with a single `NOT_A_UUID` example query parameter that fails server-side UUID parsing."""
    return flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [_token_query_param(example="NOT_A_UUID")],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        },
        _register_token_handler,
    )


def token_with_examples() -> OpenAPIApp:
    """GET /items with two named query examples, both rejected by the server's UUID parser."""
    return flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        _token_query_param(
                            examples={
                                "alpha": {"value": STALE_TOKENS[0]},
                                "beta": {"value": STALE_TOKENS[1]},
                            }
                        )
                    ],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        },
        _register_token_handler,
    )


def endlessly_novel_feedback() -> OpenAPIApp:
    # Every rejection refers to a field the parsers have never seen, so no pass is ever the last one.
    spec = build_schema(
        {
            "/users": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": {"name": {"type": "string"}}}
                            }
                        },
                    },
                    "responses": {"400": {"description": "Bad"}},
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)
    counter = count()

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        return jsonify({"messages": [f"field{next(counter)} - must not be blank"]}), 400

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def confluent_planted_bug() -> OpenAPIApp:
    # 400s use Confluent's `{error_code, message}` shape and topic-name rule, so the parser reads the ASCII pattern.
    paths = {
        "/v3/clusters/{cluster_id}/topics": {
            "post": {
                "parameters": [
                    {"name": "cluster_id", "in": "path", "required": True, "schema": {"type": "string"}},
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "topic_name": {"type": "string"},
                                    "partitions_count": {"type": "integer"},
                                    "replication_factor": {"type": "integer"},
                                },
                                "required": ["topic_name", "partitions_count", "replication_factor"],
                            }
                        }
                    },
                },
                "responses": {
                    "400": {"description": "Bad Request"},
                    "500": {"description": "Server Error"},
                },
            }
        }
    }
    spec = build_schema(paths)
    app = make_flask_app_from_schema(spec)

    @app.route("/v3/clusters/<cluster_id>/topics", methods=["POST"])
    def create_topic(cluster_id: str) -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return (
                jsonify({"error_code": 42206, "message": "Payload error. Null input provided. Data is required."}),
                400,
            )
        topic_name = body.get("topic_name")
        if not isinstance(topic_name, str) or not _TOPIC_NAME.match(topic_name):
            display = topic_name if isinstance(topic_name, str) else ""
            return (
                jsonify(
                    {
                        "error_code": 40002,
                        "message": (
                            f"Topic name is invalid: '{display}' contains one or more "
                            "characters other than ASCII alphanumerics, '.', '_' and '-'"
                        ),
                    }
                ),
                400,
            )
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def restler_planted_bug() -> OpenAPIApp:
    # Restler-generated specs can wrap the body in `request_data` while the server reads fields from the JSON root.
    paths = {
        "/api/tickets": {
            "post": {
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"request_data": {"type": "array", "items": {"type": "string"}}},
                            }
                        }
                    },
                },
                "responses": {
                    "200": {"description": "OK"},
                    "400": {"description": "Bad Request"},
                    "500": {"description": "Server Error"},
                },
            }
        }
    }
    spec = build_schema(paths)
    app = make_flask_app_from_schema(spec)

    @app.route("/api/tickets", methods=["POST"])
    def create_ticket() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("subject") is None:
            return jsonify({"error": {"code": 400, "message": "Bad Request: subject field missing"}}), 400
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def envelope_wrapped_closed_body() -> OpenAPIApp:
    # Field errors arrive as `{"error": ..., "details": {<field>: [...]}}`; the body is closed and extra keys get a 400.
    spec = build_schema(
        {
            "/api/redeem": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"token": {"type": "string", "minLength": 1}},
                                    "required": ["token"],
                                    "additionalProperties": False,
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}},
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/api/redeem", methods=["POST"])
    def redeem() -> Any:
        body = request.get_json(silent=True)
        unexpected = {key: ["Unexpected field."] for key in body if key != "token"}
        if unexpected:
            return jsonify({"error": "validation_failed", "details": unexpected}), 400
        if len(body["token"]) < 3:
            # A rule the schema cannot express, reported with a message the parsers recognize.
            return jsonify({"error": "validation_failed", "details": {"token": ["This field may not be blank."]}}), 422
        return jsonify({"ok": True})

    return OpenAPIApp(spec=spec, server=app, kind="flask")
