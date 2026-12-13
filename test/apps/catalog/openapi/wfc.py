from __future__ import annotations

from flask import Flask, jsonify, request

from test.apps.builders import build_schema, make_flask_app_from_schema
from test.apps.runtime import OpenAPIApp

WFC_TOKEN = "secret-token-123"
# Requests a freshly issued token serves before it starts returning 401.
TOKEN_USES = 1
WFC_SESSION = "sess-abc"
WFC_USERNAME = "alice"
WFC_PASSWORD = "secret"

_PROTECTED = {"/api/protected": {"get": {"responses": {"200": {"description": "OK"}}}}}


def _register_protected(app: Flask) -> None:
    @app.route("/api/protected", methods=["GET"])
    def protected() -> object:
        return jsonify({"ok": True})


def _valid_credentials() -> bool:
    creds = request.get_json(silent=True) or request.form.to_dict()
    return creds.get("username") == WFC_USERNAME and creds.get("password") == WFC_PASSWORD


def wfc_login() -> OpenAPIApp:
    # The body covers every token-extraction branch: string, coerced number, null, and non-string.
    spec = build_schema(_PROTECTED)
    app = make_flask_app_from_schema(spec)
    _register_protected(app)

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        if not _valid_credentials():
            return jsonify({"error": "bad credentials"}), 401
        response = jsonify(
            {"access_token": WFC_TOKEN, "number_token": 42, "null_token": None, "object_token": {"a": 1}}
        )
        response.headers["X-Auth-Token"] = WFC_TOKEN
        response.set_cookie("session", WFC_SESSION)
        return response

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def wfc_login_failing() -> OpenAPIApp:
    spec = build_schema(_PROTECTED)
    app = make_flask_app_from_schema(spec)
    _register_protected(app)

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        return jsonify({"error": "boom"}), 500

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def wfc_login_starting_up() -> OpenAPIApp:
    # Returns 503 for the first logins, like an auth server that comes up after the API.
    spec = build_schema(_PROTECTED)
    app = make_flask_app_from_schema(spec)
    _register_protected(app)
    attempts = 0

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return jsonify({"error": "starting up"}), 503
        return jsonify({"access_token": WFC_TOKEN})

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def wfc_login_plain() -> OpenAPIApp:
    # 200 with a non-JSON body and no cookies.
    spec = build_schema(_PROTECTED)
    app = make_flask_app_from_schema(spec)
    _register_protected(app)

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        return "not json", 200, {"Content-Type": "text/plain"}

    return OpenAPIApp(spec=spec, server=app, kind="flask")


WFC_ROLES = ("viewer", "editor", "admin")

# Enough 404s that a run which stops learning after the first one can never reach the denial.
_MISSING_BEFORE_DENIAL = 3

_ROLE_GATED = {
    "/api/open": {"get": {"responses": {"200": {"description": "OK"}}}},
    "/api/editor-only/{itemId}": {
        "delete": {
            "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "responses": {
                "204": {"description": "Deleted"},
                "401": {"description": "Unauthorized"},
                "403": {"description": "Forbidden"},
            },
        }
    },
    "/api/admin-only/{itemId}": {
        "delete": {
            "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "responses": {
                "204": {"description": "Deleted"},
                "401": {"description": "Unauthorized"},
                "403": {"description": "Forbidden"},
            },
        }
    },
    "/api/admin-boom/{itemId}": {
        "delete": {
            "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "responses": {
                "204": {"description": "Deleted"},
                "401": {"description": "Unauthorized"},
                "403": {"description": "Forbidden"},
            },
        }
    },
    "/api/missing-first/{itemId}": {
        "delete": {
            "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "responses": {
                "204": {"description": "Deleted"},
                "403": {"description": "Forbidden"},
                "404": {"description": "Not found"},
            },
        }
    },
    "/api/nobody/{itemId}": {
        "delete": {
            "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "responses": {
                "204": {"description": "Deleted"},
                "401": {"description": "Unauthorized"},
                "403": {"description": "Forbidden"},
            },
        }
    },
    "/api/validated": {
        "post": {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"amount": {"type": "integer", "minimum": 100}},
                            "required": ["amount"],
                        }
                    }
                },
            },
            "responses": {
                "201": {"description": "Created"},
                "400": {"description": "Bad amount"},
                "401": {"description": "Unauthorized"},
                "403": {"description": "Forbidden"},
                "409": {"description": "Rejected"},
            },
        }
    },
}


def wfc_role_gated(deny_status: int = 403) -> OpenAPIApp:
    spec = build_schema(_ROLE_GATED)
    app = make_flask_app_from_schema(spec)

    seen: list[str] = []
    posted: list[int] = []

    def role() -> str:
        return (request.headers.get("Authorization") or "").removeprefix("ApiKey ").strip()

    @app.route("/api/open", methods=["GET"])
    def open_endpoint() -> object:
        return jsonify({"ok": True})

    @app.route("/api/editor-only/<item_id>", methods=["DELETE"])
    def editor_only(item_id: str) -> object:
        if role() not in ("editor", "admin"):
            return jsonify({"detail": "denied"}), deny_status
        return "", 204

    @app.route("/api/admin-only/<item_id>", methods=["DELETE"])
    def admin_only(item_id: str) -> object:
        if role() != "admin":
            return jsonify({"detail": "denied"}), deny_status
        return "", 204

    @app.route("/api/admin-boom/<item_id>", methods=["DELETE"])
    def admin_boom(item_id: str) -> object:
        if role() != "admin":
            return jsonify({"detail": "denied"}), deny_status
        raise RuntimeError("boom")

    @app.route("/api/missing-first/<item_id>", methods=["DELETE"])
    def missing_first(item_id: str) -> object:
        # The id is checked before the role, so the first denial arrives only after several 404s.
        seen.append(item_id)
        if len(seen) <= _MISSING_BEFORE_DENIAL:
            return jsonify({"detail": "not found"}), 404
        if role() != "admin":
            return jsonify({"detail": "denied"}), deny_status
        return "", 204

    @app.route("/api/nobody/<item_id>", methods=["DELETE"])
    def nobody(item_id: str) -> object:
        return jsonify({"detail": "denied"}), deny_status

    @app.route("/api/validated", methods=["POST"])
    def validated() -> object:
        # Every other payload is rejected before the role check, so denials interleave with rejections for any draw.
        posted.append(1)
        if len(posted) % 2:
            return jsonify({"detail": "rejected"}), 409
        if role() != "admin":
            return jsonify({"detail": "denied"}), deny_status
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("amount"), int) or body["amount"] < 100:
            return jsonify({"detail": "bad amount"}), 400
        return jsonify({"ok": True}), 201

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def wfc_expiring_token() -> OpenAPIApp:
    """Login issues a token that dies after `TOKEN_USES` requests; re-login issues a fresh one."""
    # Schema examples fix the request count, so the token expires however many cases a platform draws.
    spec = build_schema(
        {
            "/api/protected": {
                "get": {
                    "parameters": [
                        {
                            "name": "q",
                            "in": "query",
                            "schema": {"type": "integer"},
                            "examples": {str(i): {"value": i} for i in range(1, 6)},
                        }
                    ],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Token expired"}},
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)
    issued: dict[str, int] = {}
    counter = {"n": 0}

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        creds = request.get_json(silent=True) or request.form.to_dict()
        counter["n"] += 1
        token = f"{creds.get('user', '?')}-{counter['n']}"
        issued[token] = 0
        return jsonify({"access_token": token})

    @app.route("/api/protected", methods=["GET"])
    def protected() -> object:
        token = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        used = issued.get(token)
        if used is None or used >= TOKEN_USES:
            return jsonify({"detail": "token expired"}), 401
        issued[token] = used + 1
        return jsonify({"ok": True})

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def wfc_credentials_rejected() -> OpenAPIApp:
    """Every credential is invalid; the endpoint serves anonymous callers and 401s any `Authorization`."""
    spec = build_schema(
        {
            "/api/public/{itemId}": {
                "get": {
                    "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        }
    )
    app = make_flask_app_from_schema(spec)

    @app.route("/api/public/<item_id>", methods=["GET"])
    def public(item_id: str) -> object:
        if request.headers.get("Authorization"):
            return jsonify({"detail": "Bad credentials"}), 401
        return jsonify({"ok": True})

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def wfc_role_gated_401_when_anonymous() -> OpenAPIApp:
    """No identity is authorized, and dropping credentials only moves the refusal earlier."""
    spec = build_schema(_ROLE_GATED)
    app = make_flask_app_from_schema(spec)

    def refuse() -> object:
        if not request.headers.get("Authorization"):
            return jsonify({"detail": "unauthenticated"}), 401
        return jsonify({"detail": "denied"}), 403

    @app.route("/api/open", methods=["GET"])
    def open_endpoint() -> object:
        return jsonify({"ok": True})

    @app.route("/api/nobody/<item_id>", methods=["DELETE"])
    def nobody(item_id: str) -> object:
        return refuse()

    for path, name in (
        ("/api/editor-only/<item_id>", "editor_only"),
        ("/api/admin-only/<item_id>", "admin_only"),
        ("/api/admin-boom/<item_id>", "admin_boom"),
    ):
        app.add_url_rule(path, name, refuse, methods=["DELETE"])

    @app.route("/api/validated", methods=["POST"])
    def validated() -> object:
        return refuse()

    return OpenAPIApp(spec=spec, server=app, kind="flask")


def wfc_accounts_seeded_later() -> OpenAPIApp:
    """No account exists until `POST /api/seed`; like Spring, unknown credentials get 401 on every endpoint."""
    spec = build_schema(
        {
            "/api/admin-only/{itemId}": {
                "delete": {
                    "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {
                        "204": {"description": "Deleted"},
                        "401": {"description": "Unauthorized"},
                        "403": {"description": "Forbidden"},
                    },
                }
            },
            "/api/ping": {"get": {"responses": {"200": {"description": "OK"}}}},
            "/api/seed": {"post": {"responses": {"200": {"description": "Seeded"}}}},
            "/api/whoami": {
                "get": {"responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}}}
            },
        }
    )
    app = make_flask_app_from_schema(spec)
    accounts: set[str] = set()

    def role() -> str | None:
        return (request.headers.get("Authorization") or "").removeprefix("ApiKey ").strip() or None

    @app.before_request
    def reject_unknown_credentials() -> object:
        current = role()
        # Like a `permitAll()` route, `/api/ping` never looks at credentials.
        if current is not None and current not in accounts and request.path != "/api/ping":
            return jsonify({"detail": "bad credentials"}), 401
        return None

    @app.route("/api/admin-only/<item_id>", methods=["DELETE"])
    def admin_only(item_id: str) -> object:
        current = role()
        if current is None:
            return jsonify({"detail": "unauthenticated"}), 401
        if current != "admin":
            return jsonify({"detail": "denied"}), 403
        return "", 204

    @app.route("/api/ping", methods=["GET"])
    def ping() -> object:
        return jsonify({"ok": True})

    @app.route("/api/seed", methods=["POST"])
    def seed() -> object:
        accounts.update(WFC_ROLES)
        return jsonify({"ok": True})

    @app.route("/api/whoami", methods=["GET"])
    def whoami() -> object:
        current = role()
        if current is None:
            return jsonify({"detail": "unauthenticated"}), 401
        return jsonify({"name": current})

    return OpenAPIApp(spec=spec, server=app, kind="flask")


_ORDER = {
    "type": "object",
    "properties": {"id": {"type": "integer"}, "item": {"type": "string"}, "owner": {"type": "string"}},
    "required": ["id", "item", "owner"],
}
_ORDER_RESPONSE = {"content": {"application/json": {"schema": _ORDER}}}
_OWNED_ORDERS = {
    "/api/orders": {
        "post": {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]}
                    }
                },
            },
            "responses": {"201": {"description": "Created", **_ORDER_RESPONSE}},
        }
    },
    "/api/orders/{order_id}": {
        "get": {
            "parameters": [{"name": "order_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "responses": {"200": {"description": "OK", **_ORDER_RESPONSE}, "404": {"description": "Not found"}},
        }
    },
}


_NOTE = {
    "type": "object",
    "properties": {"id": {"type": "integer"}, "order_id": {"type": "integer"}, "text": {"type": "string"}},
    "required": ["id", "order_id", "text"],
}
_NOTE_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
        }
    },
}
_NOTE_RESPONSES = {
    "201": {"description": "Created", "content": {"application/json": {"schema": _NOTE}}},
    "404": {"description": "Not found"},
}
_ORDER_ID = {"name": "order_id", "required": True, "schema": {"type": "integer"}}
_NOTE_BODY_WITH_ORDER = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {"order_id": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["order_id", "text"],
            }
        }
    },
}
_ORDER_NOTES = {
    "/api/orders/{order_id}/notes": {
        "post": {"parameters": [{**_ORDER_ID, "in": "path"}], "requestBody": _NOTE_BODY, "responses": _NOTE_RESPONSES}
    },
    "/api/notes": {
        "post": {"parameters": [{**_ORDER_ID, "in": "query"}], "requestBody": _NOTE_BODY, "responses": _NOTE_RESPONSES}
    },
    "/api/order-notes": {"post": {"requestBody": _NOTE_BODY_WITH_ORDER, "responses": _NOTE_RESPONSES}},
}

_KEYED_CREATE = {
    "put": {
        "parameters": [{**_ORDER_ID, "in": "path"}],
        "requestBody": _OWNED_ORDERS["/api/orders"]["post"]["requestBody"],
        "responses": {"201": {"description": "Created", **_ORDER_RESPONSE}, "409": {"description": "Exists"}},
    }
}


def wfc_owned_orders(
    policy: str, listing: str | None = None, writes: bool = False, security: str = "declared"
) -> OpenAPIApp:
    """Orders owned by the caller; `policy` decides what another caller sees.

    `listing` adds `GET /api/orders`: `own` lists the caller's orders, `all` everyone's, `ids` everyone's ids only,
    `all_renamed` everyone's under a differently named schema, `all_paged` everyone's, one per `offset` page,
    `issuing` creates a new order for the caller on every call and returns only it.
    `writes` adds `PUT /api/orders/{order_id}`, creating the order under that id, and note endpoints that take the
    order id in the path, query or body, accept any caller and echo the id.
    `security` is `declared` for an API key on every operation, `undeclared` for none in the schema while the server
    still requires one, `public_read` for the order read marked public with `security: []`, and `public_root` for
    `security: []` on the whole schema.
    """
    paths = _OWNED_ORDERS
    schemas: dict[str, object] = {}
    if writes:
        keyed = {"/api/orders/{order_id}": {**_OWNED_ORDERS["/api/orders/{order_id}"], **_KEYED_CREATE}}
        paths = {**_OWNED_ORDERS, **_ORDER_NOTES, **keyed}
    if listing is not None:
        items: dict[str, object] = _ORDER
        if listing == "ids":
            items = {"type": "object", "properties": {"id": {"type": "integer"}}}
        elif listing == "all_renamed":
            schemas = {"OrderSummary": _ORDER}
            items = {"$ref": "#/components/schemas/OrderSummary"}
        listed = items if listing == "issuing" else {"type": "array", "items": items}
        list_orders_spec: dict[str, object] = {
            "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": listed}}}}
        }
        if listing == "all_paged":
            list_orders_spec["parameters"] = [{"name": "offset", "in": "query", "schema": {"type": "integer"}}]
        paths = {**paths, "/api/orders": {**_OWNED_ORDERS["/api/orders"], "get": list_orders_spec}}
    if security == "public_read":
        item = paths["/api/orders/{order_id}"]
        paths = {**paths, "/api/orders/{order_id}": {**item, "get": {**item["get"], "security": []}}}
    if security in ("undeclared", "public_root"):
        spec = build_schema(
            paths, components={"schemas": schemas}, **({"security": []} if security == "public_root" else {})
        )
    else:
        spec = build_schema(
            paths,
            components={
                "schemas": schemas,
                "securitySchemes": {"apiKey": {"type": "apiKey", "in": "header", "name": "Authorization"}},
            },
            security=[{"apiKey": []}],
        )
    app = make_flask_app_from_schema(spec)
    orders: dict[int, dict[str, object]] = {}

    def caller() -> str | None:
        return (request.headers.get("Authorization") or "").removeprefix("ApiKey ").strip() or None

    @app.route("/api/orders", methods=["POST"])
    def create_order() -> object:
        user = caller()
        body = request.get_json(silent=True)
        if user is None:
            return jsonify({"detail": "unauthorized"}), 401
        if not isinstance(body, dict) or not isinstance(body.get("item"), str):
            return jsonify({"detail": "invalid"}), 400
        # One fixed order per caller keeps reported ids and bodies independent of generated data.
        order = next((order for order in orders.values() if order["owner"] == user), None) or {
            "id": len(orders) + 1,
            "item": "book",
            "owner": user,
        }
        orders[order["id"]] = order
        return jsonify(order), 201

    @app.route("/api/orders", methods=["GET"])
    def list_orders() -> object:
        user = caller()
        if user is None:
            return jsonify({"detail": "unauthorized"}), 401
        if listing == "own":
            return jsonify([order for order in orders.values() if order["owner"] == user])
        if listing == "ids":
            return jsonify([{"id": order["id"]} for order in orders.values()])
        if listing == "all_paged":
            offset = request.args.get("offset", 0, type=int)
            return jsonify(list(orders.values())[offset : offset + 1])
        if listing == "issuing":
            order = {"id": len(orders) + 1, "item": "book", "owner": user}
            orders[order["id"]] = order
            return jsonify(order)
        return jsonify(list(orders.values()))

    @app.route("/api/orders/<int:order_id>", methods=["GET"])
    def get_order(order_id: int) -> object:
        user = caller()
        order = orders.get(order_id)
        if user is None and policy != "fully_public":
            return jsonify({"detail": "unauthorized"}), 401
        if order is None:
            return jsonify({"detail": "not found"}), 404
        if user == order["owner"] or policy in ("vulnerable", "fully_public"):
            return jsonify(order)
        if policy == "public_view":
            return jsonify({**order, "item": "<hidden>"})
        if policy == "peer_html":
            return "<html>Sign in as the owner</html>", 200, {"Content-Type": "text/html"}
        return jsonify({"detail": "not found"}), 404

    @app.route("/api/orders/<int:order_id>", methods=["PUT"])
    def create_keyed_order(order_id: int) -> object:
        user = caller()
        if user is None:
            return jsonify({"detail": "unauthorized"}), 401
        if order_id in orders:
            return jsonify({"detail": "exists"}), 409
        orders[order_id] = {"id": order_id, "item": "book", "owner": user}
        return jsonify(orders[order_id]), 201

    @app.route("/api/notes", methods=["POST"])
    @app.route("/api/order-notes", methods=["POST"])
    @app.route("/api/orders/<int:order_id>/notes", methods=["POST"])
    def add_note(order_id: int | None = None) -> object:
        if caller() is None:
            return jsonify({"detail": "unauthorized"}), 401
        if order_id is None:
            body = request.get_json(silent=True)
            order_id = request.args.get("order_id", type=int) or (
                body.get("order_id") if isinstance(body, dict) else None
            )
        if order_id not in orders:
            return jsonify({"detail": "not found"}), 404
        return jsonify({"id": 7, "order_id": order_id, "text": "note"}), 201

    return OpenAPIApp(spec=spec, server=app, kind="flask")
