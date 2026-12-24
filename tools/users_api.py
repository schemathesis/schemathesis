"""In-memory implementation of the API in `benches/schemas/stateful_users.yaml`."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from io import BytesIO
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3 import HTTPHeaderDict, HTTPResponse

TIMESTAMP = "2024-01-01T00:00:00Z"
# Required fields of a request body with their minimum and maximum lengths.
# Stricter than the schema, so valid requests are also rejected and the error messages carry new information.
USER_FIELDS = {"username": (8, 30), "email": (6, 254)}
POST_FIELDS = {"title": (5, 100), "content": (10, 1000)}


class UsersApi:
    """Answers requests the way a small server does: known ids work, unknown ids and invalid bodies are rejected."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.posts: dict[str, dict[str, Any]] = {}
        self.created = 0

    def handle(self, method: str, url: str, body: bytes) -> tuple[int, Any]:
        parts = urlsplit(url)
        segments = [unquote(segment) for segment in parts.path.strip("/").split("/")]
        if segments == ["users"]:
            if method == "GET":
                return self._list_users(parts.query)
            if method == "POST":
                return self._create(self.users, USER_FIELDS, body)
        elif len(segments) == 2 and segments[0] in ("users", "posts"):
            is_user = segments[0] == "users"
            items, fields = (self.users, USER_FIELDS) if is_user else (self.posts, POST_FIELDS)
            if segments[1] not in items:
                return 404, {"detail": "Not found"}
            if method == "GET":
                return 200, items[segments[1]]
            if method == "PUT":
                return self._update(items[segments[1]], fields, body)
            if method == "DELETE":
                del items[segments[1]]
                return 204, None
        elif len(segments) == 3 and segments[0] == "users" and segments[2] == "posts":
            if segments[1] not in self.users:
                return 404, {"detail": "Not found"}
            if method == "GET":
                return 200, {"posts": [post for post in self.posts.values() if post["authorId"] == segments[1]]}
            if method == "POST":
                return self._create(self.posts, POST_FIELDS, body, authorId=segments[1])
        else:
            return 404, {"detail": "Not found"}
        return 405, {"detail": "Method Not Allowed"}

    def _list_users(self, query: str) -> tuple[int, Any]:
        parameters = parse_qs(query, keep_blank_values=True)
        for name in ("limit", "offset"):
            for value in parameters.get(name, []):
                if not value.isdecimal():
                    message = "Input should be a valid integer, unable to parse string as an integer"
                    return 422, _validation_error("query", name, message, "int_parsing")
        return 200, {"users": list(self.users.values())[:10], "total": len(self.users)}

    def _create(
        self, items: dict[str, dict[str, Any]], fields: dict[str, tuple[int, int]], body: bytes, **extra: str
    ) -> tuple[int, Any]:
        data, error = _parse(body, fields, is_partial=False)
        if error is not None:
            return 422, error
        self.created += 1
        id = str(uuid.UUID(int=self.created, version=4))
        items[id] = {"id": id, **data, **extra, "createdAt": TIMESTAMP, "updatedAt": TIMESTAMP}
        return 201, items[id]

    def _update(self, item: dict[str, Any], fields: dict[str, tuple[int, int]], body: bytes) -> tuple[int, Any]:
        data, error = _parse(body, fields, is_partial=True)
        if error is not None:
            return 422, error
        item.update(data)
        return 200, item


def _validation_error(location: str, name: str, message: str, kind: str, **context: int) -> dict[str, Any]:
    return {"detail": [{"loc": [location, name], "msg": message, "type": kind, "ctx": context}]}


def _parse(
    body: bytes, fields: dict[str, tuple[int, int]], *, is_partial: bool
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        data = json.loads(body)
    except ValueError:
        return {}, {"detail": [{"loc": ["body", 0], "msg": "JSON decode error", "type": "json_invalid"}]}
    if not isinstance(data, dict):
        message = "Input should be a valid dictionary or object to extract fields from"
        return {}, {"detail": [{"loc": ["body"], "msg": message, "type": "model_attributes_type"}]}
    known = {}
    for name, (minimum, maximum) in fields.items():
        if name not in data:
            if is_partial:
                continue
            return {}, _validation_error("body", name, "Field required", "missing")
        value = data[name]
        if not isinstance(value, str):
            return {}, _validation_error("body", name, "Input should be a valid string", "string_type")
        if len(value) < minimum:
            message = f"String should have at least {minimum} characters"
            return {}, _validation_error("body", name, message, "string_too_short", min_length=minimum)
        if len(value) > maximum:
            message = f"String should have at most {maximum} characters"
            return {}, _validation_error("body", name, message, "string_too_long", max_length=maximum)
        known[name] = value
    return known, None


@contextmanager
def serve_users_api() -> Iterator[None]:
    """Answer every `requests` call from a fresh in-memory API; everything above the connection runs as usual."""
    api = UsersApi()

    def send(adapter: HTTPAdapter, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        assert request.method is not None and request.url is not None
        body = request.body or b""
        status, content = api.handle(request.method, request.url, body.encode() if isinstance(body, str) else body)
        data = b"" if content is None else json.dumps(content).encode()
        response = HTTPResponse(
            body=BytesIO(data),
            headers=HTTPHeaderDict({"Content-Type": "application/json", "Content-Length": str(len(data))}),
            status=status,
            reason=HTTPStatus(status).phrase,
            version=11,
            preload_content=False,
        )
        return adapter.build_response(request, response)

    with patch.object(HTTPAdapter, "send", new=send):
        yield
