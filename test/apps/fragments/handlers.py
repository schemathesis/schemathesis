from __future__ import annotations

import csv
import json
import uuid
from collections.abc import Container
from time import sleep
from typing import Any

import jsonschema_rs
from flask import Flask, Response, jsonify, request
from werkzeug.exceptions import BadRequest, GatewayTimeout, InternalServerError

from test.apps.fragments.schemas import PAYLOAD_SCHEMA, deep_leaf_bug_components

# base64("test:test")
_BASIC_AUTH_TOKEN = "Basic dGVzdDp0ZXN0"

_PAYLOAD_VALIDATOR = jsonschema_rs.Draft4Validator({"anyOf": [{"type": "null"}, PAYLOAD_SCHEMA]})


def null_name_lookup(registry: Container[object], key: object) -> Any:
    if key not in registry:
        return "", 404
    # Planted bug: required `name` is null for entries that exist
    return jsonify({"name": None}), 200


def register_success(app: Flask) -> None:
    @app.route("/api/success", methods=["GET"])
    def success_endpoint() -> Any:
        return jsonify({"success": True})


def register_per_path_servers(app: Flask) -> None:
    @app.route("/zone-a/api/admin", methods=["GET"])
    def per_path_servers_admin() -> Any:
        return jsonify({"zone": "a"})

    @app.route("/zone-b/api/public", methods=["GET"])
    def per_path_servers_public() -> Any:
        return jsonify({"zone": "b"})


def register_failure(app: Flask) -> None:
    @app.route("/api/failure", methods=["GET"])
    def failure_endpoint() -> Any:
        raise InternalServerError


def register_multiple_failures(app: Flask) -> None:
    @app.route("/api/multiple_failures", methods=["GET"])
    def multiple_failures_endpoint() -> Any:
        try:
            id_value = int(request.args["id"])
        except KeyError:
            return jsonify({"detail": "Missing `id`"}), 400
        except ValueError:
            return jsonify({"detail": "Invalid `id`"}), 400
        if id_value == 0:
            raise InternalServerError
        if id_value > 0:
            raise GatewayTimeout
        return jsonify({"result": "OK"})


def register_payload(app: Flask) -> None:
    @app.route("/api/payload", methods=["POST"])
    def payload_endpoint() -> Any:
        try:
            data = request.json
            try:
                _PAYLOAD_VALIDATOR.validate(data)
            except jsonschema_rs.ValidationError:
                return jsonify({"detail": "Validation error"}), 400
        except BadRequest:
            data = {"name": "Nothing!"}
        return jsonify(data)


def register_unsatisfiable(app: Flask) -> None:
    @app.route("/api/unsatisfiable", methods=["POST"])
    def unsatisfiable_endpoint() -> Any:
        return jsonify({"result": "IMPOSSIBLE!"})


def register_multipart(app: Flask) -> None:
    @app.route("/api/multipart", methods=["POST"])
    def multipart_endpoint() -> Any:
        files = {name: value.stream.read().decode() for name, value in request.files.items()}
        return jsonify(**files, **request.form.to_dict())


def register_csv_payload(app: Flask) -> None:
    @app.route("/api/csv", methods=["POST"])
    def csv_endpoint() -> Any:
        if request.content_type and not request.content_type.startswith("text/csv"):
            return jsonify({"detail": f"Expected text/csv payload, got {request.content_type}"}), 500
        text = request.get_data(as_text=True)
        rows = list(csv.DictReader(text.splitlines())) if text else []
        return jsonify(rows)


def register_identical_query_parameters(app: Flask) -> None:
    @app.route("/api/twin_a", methods=["GET"])
    def twin_a_endpoint() -> Any:
        return jsonify({"twin": "a"})

    @app.route("/api/twin_b", methods=["GET"])
    def twin_b_endpoint() -> Any:
        return jsonify({"twin": "b"})


def register_resource_pool(app: Flask, existing_ids: frozenset[int]) -> None:
    @app.route("/api/items/<item_id>", methods=["GET"])
    def resource_pool_endpoint(item_id: str) -> Any:
        try:
            exists = int(item_id) in existing_ids
        except ValueError:
            exists = False
        return jsonify({"exists": exists}), 200 if exists else 404


def register_resource_update(app: Flask) -> None:
    @app.route("/api/items/<item_id>", methods=["GET", "PATCH"])
    def resource_update_endpoint(item_id: str) -> Any:
        if item_id != "12":
            return jsonify({}), 404
        return jsonify({"id": 12}), 200


def register_flaky(app: Flask) -> None:
    app.config["flaky_should_fail"] = True

    @app.route("/api/flaky", methods=["GET"])
    def flaky_endpoint() -> Any:
        if app.config["flaky_should_fail"]:
            app.config["flaky_should_fail"] = False
            raise InternalServerError
        return jsonify({"result": "flaky!"})


def register_ignored_auth(app: Flask) -> None:
    @app.route("/api/ignored_auth", methods=["GET"])
    def ignored_auth_endpoint() -> Any:
        return jsonify({"has_auth": "Authorization" in request.headers})


def register_bearer_auth_ignored(app: Flask, *, anonymous_status: int) -> None:
    @app.route("/api/bearer_auth_ignored/<int:item_id>", methods=["DELETE"])
    def bearer_auth_ignored_endpoint(item_id: int) -> Any:
        if "Authorization" not in request.headers:
            return "", anonymous_status
        return "", 204


def register_linked_get_server_error(app: Flask) -> None:
    @app.route("/api/items", methods=["POST"])
    def create_item() -> Any:
        return jsonify({"id": 1}), 201

    @app.route("/api/items/<int:item_id>", methods=["GET"])
    def get_item(item_id: int) -> Any:
        return jsonify({}), 500


_SUCCESS_RESPONSE = {"read": "success!"}


def register_form(app: Flask) -> None:
    @app.route("/api/form", methods=["POST"])
    def form_endpoint() -> Any:
        if not (request.content_type or "").startswith("application/x-www-form-urlencoded"):
            return jsonify({"detail": "Expected application/x-www-form-urlencoded payload"}), 500
        data = request.form
        for field in ("first_name", "last_name"):
            if field not in data:
                return jsonify({"detail": f"Missing `{field}`"}), 400
            if not isinstance(data[field], str):
                return jsonify({"detail": f"Invalid `{field}`"}), 400
        return jsonify({"size": request.content_length})


def register_upload_file(app: Flask) -> None:
    @app.route("/api/upload_file", methods=["POST"])
    def upload_file_endpoint() -> Any:
        return jsonify({"size": request.content_length})


def register_always_incorrect(app: Flask) -> None:
    @app.route("/api/always_incorrect", methods=["GET"])
    def always_incorrect_endpoint() -> Any:
        return Response('{"detail": "Always incorrect"}', status=400, content_type="application/json")


def register_empty(app: Flask) -> None:
    @app.route("/api/empty", methods=["GET"])
    def empty_endpoint() -> Any:
        return Response(status=204)


def register_empty_string(app: Flask) -> None:
    @app.route("/api/empty_string", methods=["GET"])
    def empty_string_endpoint() -> Any:
        return Response(response="")


def register_recursive(app: Flask) -> None:
    @app.route("/api/recursive", methods=["GET"])
    def recursive_endpoint() -> Any:
        return jsonify({"children": [{"children": [{"children": []}]}]})


def register_invalid_response(app: Flask) -> None:
    @app.route("/api/invalid_response", methods=["GET"])
    def invalid_response_endpoint() -> Any:
        return jsonify({"random": "key"})


def register_invalid_path_parameter(app: Flask) -> None:
    @app.route("/api/invalid_path_parameter/<path_id>", methods=["GET"])
    def invalid_path_parameter_endpoint(path_id: str) -> Any:
        return jsonify({"success": True})


def register_reserved(app: Flask) -> None:
    @app.route("/api/foo:bar", methods=["GET"])
    def reserved_endpoint() -> Any:
        return jsonify({"success": True})


def register_conformance(app: Flask) -> None:
    @app.route("/api/conformance", methods=["GET"])
    def conformance_endpoint() -> Any:
        # Returns a fresh UUID where the schema requires the literal "foo".
        return jsonify({"value": uuid.uuid4().hex})


def register_cp866(app: Flask) -> None:
    @app.route("/api/cp866", methods=["GET"])
    def cp866_endpoint() -> Any:
        return Response("Тест".encode("cp866"), content_type="text/plain;charset=cp866")


def register_read_only(app: Flask) -> None:
    @app.route("/api/read_only", methods=["GET"])
    def read_only_endpoint() -> Any:
        return jsonify(_SUCCESS_RESPONSE)


def register_write_only(app: Flask) -> None:
    @app.route("/api/write_only", methods=["POST"])
    def write_only_endpoint() -> Any:
        data = request.get_json()
        if isinstance(data, dict) and len(data) == 1 and isinstance(data.get("write"), int):
            return jsonify(_SUCCESS_RESPONSE)
        raise InternalServerError


def register_text(app: Flask) -> None:
    @app.route("/api/text", methods=["GET"])
    def text_endpoint() -> Any:
        return Response("Text response", content_type="text/plain")


def register_plain_text_body(app: Flask) -> None:
    @app.route("/api/text", methods=["POST"])
    def plain_text_body_endpoint() -> Any:
        if not (request.content_type or "").startswith("text/plain"):
            return Response("Expected text/plain payload", status=500, content_type="text/plain")
        return Response(request.get_data(), content_type="text/plain")


def register_teapot(app: Flask) -> None:
    @app.route("/api/teapot", methods=["POST"])
    def teapot_endpoint() -> Any:
        return jsonify({"success": True}), 418


def register_malformed_json(app: Flask) -> None:
    @app.route("/api/malformed_json", methods=["GET"])
    def malformed_json_endpoint() -> Any:
        return Response('{"malformed', content_type="application/json")


def register_invalid(app: Flask) -> None:
    @app.route("/api/invalid", methods=["POST"])
    def invalid_endpoint() -> Any:
        return jsonify({"success": True})


def register_slow(app: Flask) -> None:
    @app.route("/api/slow", methods=["GET"])
    def slow_endpoint() -> Any:
        sleep(0.5)
        return jsonify({"success": True})


# Hop-by-hop and entity headers from RFC 7230 plus WSGI-managed framing — emitting these
# as response headers conflicts with the server's own framing and aborts the response.
_RESPONSE_RESERVED_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "expect",
        "proxy-authenticate",
        "proxy-authorization",
    }
)


def register_headers(app: Flask) -> None:
    @app.route("/api/headers", methods=["GET"])
    def headers_endpoint() -> Any:
        values = dict(request.headers)
        safe = {
            k: v
            for k, v in values.items()
            if k.lower() not in _RESPONSE_RESERVED_HEADERS and not any(c in v for c in "\r\n\x00")
        }
        return Response(json.dumps(values), content_type="application/json", headers=safe)


def register_path_variable(app: Flask) -> None:
    @app.route("/api/path_variable/<key>", methods=["GET"])
    def path_variable_endpoint(key: str) -> Any:
        return jsonify({"success": True})


def register_array_path_variable(app: Flask) -> None:
    # The empty route accepts the wire form of an empty array, which a real server would too.
    @app.route("/api/array_path_variable/", methods=["GET"])
    @app.route("/api/array_path_variable/<keys>", methods=["GET"])
    def array_path_variable_endpoint(keys: str = "") -> Any:
        return jsonify({"success": True})


def register_custom_format(app: Flask) -> None:
    @app.route("/api/custom_format", methods=["GET"])
    def custom_format_endpoint() -> Any:
        if "id" not in request.args:
            return jsonify({"detail": "Missing `id`"}), 400
        if not request.args["id"].isdigit():
            return jsonify({"detail": "Invalid `id`"}), 400
        return jsonify({"value": request.args["id"]})


def register_basic(app: Flask) -> None:
    @app.route("/api/basic", methods=["GET"])
    def basic_endpoint() -> Any:
        if request.headers.get("Authorization") == _BASIC_AUTH_TOKEN:
            return jsonify({"secret": 42})
        return {"detail": "Unauthorized"}, 401


def register_sessions_and_log_event(app: Flask) -> None:
    @app.route("/api/sessions", methods=["POST"])
    def sessions_endpoint() -> Any:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return "", 400
        session_id = data.get("sessionId")
        if not isinstance(session_id, str):
            return "", 400
        return jsonify({"sessionId": session_id}), 201

    @app.route("/api/log_event", methods=["POST"])
    def log_event_endpoint() -> Any:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict) or "message" not in data:
            return "", 400
        return "", 200


_DEEP_LEAF_RELAXED_VALIDATOR = jsonschema_rs.Draft7Validator(
    {
        "$ref": "#/components/schemas/DeepLeafRoot",
        "components": {"schemas": {**deep_leaf_bug_components(), "DeepLeafDepth3": {"type": "object"}}},
    }
)


def register_deep_leaf_bug(app: Flask) -> None:
    @app.route("/api/deep_leaf_bug", methods=["POST"])
    def deep_leaf_bug_endpoint() -> Any:
        body = request.get_json(silent=True)
        if body is None:
            return jsonify({"error": "expected json"}), 400
        if not _DEEP_LEAF_RELAXED_VALIDATOR.is_valid(body):
            return jsonify({"error": "invalid"}), 400
        return jsonify({"ok": True}), 200


def register_header_constraint_bug(app: Flask) -> None:
    @app.route("/api/header_constraint_bug", methods=["GET"])
    def header_constraint_bug_endpoint() -> Any:
        if not request.headers.get("X-Token"):
            return jsonify({"error": "X-Token required"}), 400
        return jsonify({"ok": True}), 200


def register_one_of_branch_bug(app: Flask) -> None:
    @app.route("/api/one_of_branch_bug", methods=["POST"])
    def one_of_branch_bug_endpoint() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "expected object"}), 400
        return jsonify({"ok": True}), 200


def register_additional_properties_bug(app: Flask) -> None:
    @app.route("/api/additional_properties_bug", methods=["POST"])
    def additional_properties_bug_endpoint() -> Any:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "expected object"}), 400
        for value in body.values():
            if not isinstance(value, str):
                return jsonify({"error": "values must be strings"}), 400
        return jsonify({"ok": True}), 200


_CHILDREN_BY_PARENT = {"1": ["c11", "c12"], "2": ["c21", "c22"], "3": []}


def register_parents_with_children(app: Flask) -> None:
    # Parent IDs are JSON integers, while the path parameters declare strings.
    @app.route("/api/parents", methods=["GET"])
    def list_parents() -> Any:
        if request.args.get("limit") == "0":
            # A warning next to an empty page, as some REST APIs send.
            return jsonify({"data": [], "errors": [{"message": "Empty page"}]}), 200
        return jsonify({"data": [{"id": int(parent)} for parent in _CHILDREN_BY_PARENT]}), 200

    @app.route("/api/parents/<parent_id>/children", methods=["GET"])
    def list_children(parent_id: str) -> Any:
        if parent_id not in _CHILDREN_BY_PARENT:
            return jsonify({"detail": "Unknown parent"}), 404
        return jsonify({"data": [{"id": child} for child in _CHILDREN_BY_PARENT[parent_id]]}), 200

    @app.route("/api/parents/<parent_id>/children/<child_id>", methods=["GET"])
    def get_child(parent_id: str, child_id: str) -> Any:
        if child_id not in _CHILDREN_BY_PARENT.get(parent_id, []):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"id": child_id}), 200

    @app.route("/api/parents/<parent_id>/children/<child_id>/toys", methods=["GET"])
    def list_toys(parent_id: str, child_id: str) -> Any:
        if child_id not in _CHILDREN_BY_PARENT.get(parent_id, []):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"data": [{"id": f"{child_id}-toy"}]}), 200

    @app.route("/api/children/<child_id>", methods=["GET"])
    def get_child_by_query(child_id: str) -> Any:
        if child_id not in _CHILDREN_BY_PARENT.get(request.args.get("parentId", ""), []):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"id": child_id}), 200

    @app.route("/api/parents/<parent_id>/adoptions", methods=["POST"])
    def adopt(parent_id: str) -> Any:
        body = request.get_json(silent=True) or {}
        if body.get("childId") not in _CHILDREN_BY_PARENT.get(parent_id, []):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"ok": True}), 200

    @app.route("/api/parents/<parent_id>/children/<child_id>/notes", methods=["POST"])
    def add_note(parent_id: str, child_id: str) -> Any:
        if child_id not in _CHILDREN_BY_PARENT.get(parent_id, []):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"ok": True}), 200

    @app.route("/api/parents/<parent_id>/guardians", methods=["POST"])
    def guard(parent_id: str) -> Any:
        body = request.get_json(silent=True) or {}
        if body.get("wardId", body.get("childId")) not in _CHILDREN_BY_PARENT.get(parent_id, []):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"ok": True}), 200

    @app.route("/api/parents/<parent_id>/adoptions/batch", methods=["POST"])
    def adopt_many(parent_id: str) -> Any:
        body = request.get_json(silent=True) or {}
        children = _CHILDREN_BY_PARENT.get(parent_id, [])
        if not all(child in children for child in body.get("childIds", [])):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"ok": True}), 200

    @app.route("/api/transfers", methods=["POST"])
    def transfer() -> Any:
        body = request.get_json(silent=True) or {}
        if body.get("childId") not in _CHILDREN_BY_PARENT.get(body.get("parentId"), []):
            return jsonify({"detail": "Unknown child"}), 404
        return jsonify({"ok": True}), 200


def register_languages_with_codes(app: Flask) -> None:
    @app.route("/languages/", methods=["GET"])
    def list_languages() -> Any:
        return jsonify({"results": [{"code": "en"}]}), 200

    @app.route("/languages/<code>", methods=["DELETE"])
    def delete_language(code: str) -> Any:
        return "", 204


def register_basic_with_query(app: Flask) -> None:
    @app.route("/api/basic_query", methods=["GET"])
    def basic_query_endpoint() -> Any:
        if request.headers.get("Authorization") == _BASIC_AUTH_TOKEN:
            return jsonify({"ok": True})
        return {"detail": "Unauthorized"}, 401


def register_flaky_branch_blocks(app: Flask) -> None:
    created = 0

    # Every second create conflicts, so Hypothesis cannot replay a stateful suite and ends it as flaky.
    @app.route("/branches", methods=["POST"])
    def create_branch() -> Any:
        nonlocal created
        created += 1
        if created % 2 == 0:
            return jsonify({}), 409
        return jsonify({"id": created}), 201

    @app.route("/blocks", methods=["POST"])
    def create_block() -> Any:
        return jsonify({}), 422


def register_linked_users_create(app: Flask) -> None:
    @app.route("/users", methods=["POST"])
    def create_user() -> Any:
        return jsonify({"id": 1}), 201


def register_linked_users(app: Flask) -> None:
    register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id: int) -> Any:
        return jsonify({"id": user_id})
