from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Literal, NamedTuple

from flask import jsonify, request

from test.apps.builders import build_schema, make_flask_app_from_schema
from test.apps.runtime import OpenAPIApp

RailsEnvelope = Literal["modern", "legacy", "wrapped"]

_BOUNDED_FIELDS: tuple[tuple[str, int, int], ...] = (
    ("username", 3, 30),
    ("title", 5, 80),
    ("description", 10, 200),
)

_STATUS_DESCRIPTIONS = {400: "Bad Request", 422: "Unprocessable Entity"}


class Violation(NamedTuple):
    field: str
    minimum: int
    maximum: int
    too_short: bool

    @property
    def limit(self) -> int:
        return self.minimum if self.too_short else self.maximum


class Envelope(NamedTuple):
    status: int
    not_an_object: object
    render: Callable[[list[Violation]], object]


def planted_bug(envelope: Envelope) -> OpenAPIApp:
    # A 500 hides behind length-bounded fields that only the framework's validation errors reveal.
    paths = {
        "/users": {
            "post": {
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "username": {"type": "string"},
                                    "title": {"type": "string"},
                                    "description": {"type": "string"},
                                    "tags": {"type": "array", "items": {"type": "string"}},
                                },
                                "required": [field for field, _, _ in _BOUNDED_FIELDS],
                            }
                        }
                    },
                },
                "responses": {
                    str(envelope.status): {"description": _STATUS_DESCRIPTIONS[envelope.status]},
                    "500": {"description": "Server Error"},
                },
            }
        }
    }
    spec = build_schema(paths)
    app = make_flask_app_from_schema(spec)

    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _respond(envelope.not_an_object, envelope.status)
        violations: list[Violation] = []
        for field, minimum, maximum in _BOUNDED_FIELDS:
            value = body.get(field, "")
            if not isinstance(value, str):
                value = ""
            too_short = len(value) < minimum
            if too_short or len(value) > maximum:
                violations.append(Violation(field, minimum, maximum, too_short))
        if violations:
            return _respond(envelope.render(violations), envelope.status)
        return "", 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def _respond(payload: object, status: int) -> Any:
    if isinstance(payload, str):
        return payload, status, {"Content-Type": "text/plain; charset=utf-8"}
    return jsonify(payload), status


def _kin_openapi(message: str) -> str:
    return f"request body has an error: doesn't match schema #/components/schemas/User: {message}\n\n"


def _render_kin_openapi(violations: list[Violation]) -> object:
    # The validator's `MultiError` option reports every violation, each followed by schema and value dumps.
    return _kin_openapi(
        "\n | ".join(
            f'Error at "/{violation.field}": {"minimum" if violation.too_short else "maximum"} string length is '
            f'{violation.limit}\nSchema:\n  {{}}\n\nValue:\n  ""'
            for violation in violations
        )
    )


def _render_ajv(violations: list[Violation]) -> object:
    # Structured `keyword` and `params.limit` carry the size bounds.
    return {
        "errors": [
            {
                "instancePath": f"/{violation.field}",
                "schemaPath": f"#/properties/{violation.field}/{'minLength' if violation.too_short else 'maxLength'}",
                "keyword": "minLength" if violation.too_short else "maxLength",
                "params": {"limit": violation.limit},
                "message": f"must NOT have {'fewer' if violation.too_short else 'more'} than {violation.limit} characters",
            }
            for violation in violations
        ]
    }


def _hono_zod(issues: list[dict[str, object]]) -> object:
    # Hono's zod validator serializes zod 4 issues into `error.message`.
    return {"success": False, "error": {"name": "ZodError", "message": json.dumps(issues, indent=2)}}


def _render_hono_zod(violations: list[Violation]) -> object:
    return _hono_zod(
        [
            {
                "origin": "string",
                "code": "too_small" if violation.too_short else "too_big",
                "minimum" if violation.too_short else "maximum": violation.limit,
                "inclusive": True,
                "path": [violation.field],
                "message": f"Too {'small' if violation.too_short else 'big'}: expected string to have "
                f"{'>=' if violation.too_short else '<='}{violation.limit} characters",
            }
            for violation in violations
        ]
    )


def _render_laravel(violations: list[Violation]) -> object:
    errors: dict[str, list[str]] = {}
    for violation in violations:
        if violation.too_short:
            message = f"The {violation.field} field must be at least {violation.limit} characters."
        else:
            message = f"The {violation.field} field must not be greater than {violation.limit} characters."
        errors.setdefault(violation.field, []).append(message)
    return {"message": "The given data was invalid.", "errors": errors}


def _rails_messages(violations: list[Violation]) -> list[tuple[str, str]]:
    return [
        (
            violation.field,
            f"is too short (minimum is {violation.limit} characters)"
            if violation.too_short
            else f"is too long (maximum is {violation.limit} characters)",
        )
        for violation in violations
    ]


def _rails_grouped(messages: list[tuple[str, str]]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for field, message in messages:
        grouped.setdefault(field, []).append(message)
    return grouped


def _rails_legacy(messages: list[tuple[str, str]]) -> dict[str, list[str]]:
    return {"errors": [f"{field.replace('_', ' ').capitalize()} {message}" for field, message in messages]}


def _render_rust_validator(violations: list[Violation]) -> object:
    # validator's default text as axum-valid sends it; both bounds of `length` come in every message.
    return "\n".join(
        f'{violation.field}: Validation error: length [{{"min": Number({violation.minimum}), '
        f'"max": Number({violation.maximum})}}]'
        for violation in violations
    )


def _render_ecto(violations: list[Violation]) -> object:
    return {
        "errors": _rails_grouped(
            [
                (
                    violation.field,
                    f"should be {'at least' if violation.too_short else 'at most'} {violation.limit} character(s)",
                )
                for violation in violations
            ]
        )
    }


_RAILS_NOT_AN_OBJECT = [("base", "must be a valid JSON object")]


AJV = Envelope(400, {"errors": []}, _render_ajv)
HONO_ZOD = Envelope(
    400,
    _hono_zod(
        [
            {
                "expected": "object",
                "code": "invalid_type",
                "path": [],
                "message": "Invalid input: expected object, received string",
            }
        ]
    ),
    _render_hono_zod,
)
RUST_VALIDATOR = Envelope(
    400,
    "Failed to deserialize the JSON body into the target type: invalid type: sequence, expected struct Body "
    "at line 1 column 1",
    _render_rust_validator,
)
ECTO = Envelope(422, {"errors": {}}, _render_ecto)
KIN_OPENAPI = Envelope(400, _kin_openapi("value must be an object"), _render_kin_openapi)
LARAVEL = Envelope(422, {"message": "The given data was invalid.", "errors": {}}, _render_laravel)
RAILS: dict[RailsEnvelope, Envelope] = {
    "modern": Envelope(
        422,
        _rails_grouped(_RAILS_NOT_AN_OBJECT),
        lambda violations: _rails_grouped(_rails_messages(violations)),
    ),
    "legacy": Envelope(
        422,
        _rails_legacy(_RAILS_NOT_AN_OBJECT),
        lambda violations: _rails_legacy(_rails_messages(violations)),
    ),
    "wrapped": Envelope(
        422,
        {"errors": _rails_grouped(_RAILS_NOT_AN_OBJECT)},
        lambda violations: {"errors": _rails_grouped(_rails_messages(violations))},
    ),
}
