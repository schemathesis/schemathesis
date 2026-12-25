from __future__ import annotations

import json
from collections.abc import Callable
from functools import lru_cache, partial
from os import PathLike
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NoReturn, TypeVar, cast

from schemathesis import wfc
from schemathesis.config import SchemathesisConfig
from schemathesis.core.app_output import inside_application
from schemathesis.core.errors import LoaderError, LoaderErrorKind, TooDeeplyNested
from schemathesis.core.loaders import load_from_url, prepare_request_kwargs, raise_for_status, require_relative_url
from schemathesis.core.transport import load_json, load_json_lossy
from schemathesis.hooks import load_with_hooks
from schemathesis.python import django, wsgi

if TYPE_CHECKING:
    from graphql import DocumentNode

    from schemathesis.config import ProjectConfig
    from schemathesis.specs.graphql.schemas import GraphQLSchema


def from_asgi(path: str, app: Any, *, config: SchemathesisConfig | None = None, **kwargs: Any) -> GraphQLSchema:
    """Load GraphQL schema from an ASGI application via introspection.

    Args:
        path: Relative URL path to the GraphQL endpoint (e.g., "/graphql")
        app: ASGI application instance
        config: Custom configuration. If `None`, uses auto-discovered config
        **kwargs: Additional request parameters passed to the ASGI test client.

    Example:
        ```python
        from fastapi import FastAPI
        import schemathesis

        app = FastAPI()
        schema = schemathesis.graphql.from_asgi("/graphql", app)
        ```

    """
    from schemathesis.python import asgi

    require_relative_url(path)
    with inside_application(), asgi.get_client(app) as client, django.explain_disallowed_host(app, host=asgi.HOST):

        def fetch(request_kwargs: dict[str, Any]) -> Any:
            response = load_from_url(client.post, url=path, **request_kwargs)
            return extract_schema_from_response(response, lambda r: load_json_lossy(r.content, r.encoding))

        schema = _introspect(fetch, kwargs, path)
    loaded = _from_dict(schema, config=config, app=app)
    loaded.location = path
    return loaded


def from_wsgi(path: str, app: Any, *, config: SchemathesisConfig | None = None, **kwargs: Any) -> GraphQLSchema:
    """Load GraphQL schema from a WSGI application via introspection.

    Args:
        path: Relative URL path to the GraphQL endpoint (e.g., "/graphql")
        app: WSGI application instance
        config: Custom configuration. If `None`, uses auto-discovered config
        **kwargs: Additional request parameters passed to the WSGI test client.

    Example:
        ```python
        from flask import Flask
        import schemathesis

        app = Flask(__name__)
        schema = schemathesis.graphql.from_wsgi("/graphql", app)
        ```

    """
    require_relative_url(path)
    prepare_request_kwargs(kwargs)
    client = wsgi.get_client(app)

    def fetch(request_kwargs: dict[str, Any]) -> Any:
        response = client.post(path=path, **request_kwargs)
        with django.explain_disallowed_host(app, host=wsgi.HOST):
            raise_for_status(response)
        return extract_schema_from_response(
            response, lambda r: load_json_lossy(r.get_data(), r.mimetype_params.get("charset", "utf-8"))
        )

    with inside_application():
        schema = _introspect(fetch, kwargs, path)
    loaded = _from_dict(schema, config=config, app=app)
    loaded.location = path
    return loaded


def from_url(
    url: str, *, config: SchemathesisConfig | None = None, wait_for_schema: float | None = None, **kwargs: Any
) -> GraphQLSchema:
    """Load GraphQL schema from a URL via introspection query.

    Args:
        url: Full URL to the GraphQL endpoint
        config: Custom configuration. If `None`, uses auto-discovered config
        wait_for_schema: Maximum time in seconds to wait for schema availability
        **kwargs: Additional parameters passed to `requests.post()` (headers, timeout, auth, etc.).

    Example:
        ```python
        import schemathesis

        # Basic usage
        schema = schemathesis.graphql.from_url("https://api.example.com/graphql")

        # With authentication and timeout
        schema = schemathesis.graphql.from_url(
            "https://api.example.com/graphql",
            headers={"Authorization": "Bearer token"},
            timeout=30,
            wait_for_schema=10.0
        )
        ```

    """
    from schemathesis.transport.requests import request_schema

    if config is None:
        config = SchemathesisConfig.discover()
    if wait_for_schema is None:
        wait_for_schema = config.wait_for_schema
    kwargs = {**config.projects.get_default().schema_request_kwargs(), **kwargs}

    def fetch(request_kwargs: dict[str, Any]) -> Any:
        response = load_from_url(
            partial(request_schema, "POST"), url=url, wait_for_schema=wait_for_schema, **request_kwargs
        )
        return extract_schema_from_response(response, lambda r: load_json_lossy(r.content, r.encoding))

    schema = _introspect(fetch, kwargs, url)
    loaded = from_dict(schema, config=config)
    loaded.location = url
    return loaded


def from_path(
    path: PathLike | str, *, config: SchemathesisConfig | None = None, encoding: str = "utf-8"
) -> GraphQLSchema:
    """Load GraphQL schema from a filesystem path.

    Args:
        path: File path to the GraphQL schema file (.graphql, .gql)
        config: Custom configuration. If `None`, uses auto-discovered config
        encoding: Text encoding for reading the file

    Example:
        ```python
        import schemathesis

        # Load from GraphQL SDL file
        schema = schemathesis.graphql.from_path("./schema.graphql")
        ```

    """
    with open(path, encoding=encoding) as file:
        loaded = from_file(file=file, config=config)
    loaded.location = Path(path).absolute().as_uri()
    return loaded


def from_file(file: IO[str] | str, *, config: SchemathesisConfig | None = None) -> GraphQLSchema:
    """Load GraphQL schema from a file-like object or string.

    Args:
        file: File-like object or raw string containing GraphQL SDL
        config: Custom configuration. If `None`, uses auto-discovered config

    Example:
        ```python
        import schemathesis

        # From GraphQL SDL string
        schema_sdl = '''
            type Query {
                user(id: ID!): User
            }
            type User {
                id: ID!
                name: String!
            }
        '''
        schema = schemathesis.graphql.from_file(schema_sdl)

        # From file object
        with open("schema.graphql") as f:
            schema = schemathesis.graphql.from_file(f)
        ```

    """
    import graphql

    if isinstance(file, str):
        data = file
    else:
        data = file.read()
    try:
        document = graphql.build_schema(data)
        result = graphql.execute(document, get_introspection_query_ast())
        # Without `is_awaitable`, `result` is an `ExecutionResult`
        result = cast(graphql.ExecutionResult, result)
        # `build_schema` validated `document` and the introspection query is fixed, so `result.data` is not `None`
        schema = cast(dict[str, Any], result.data)
        # A schema library in the same process can replace graphql-core's shared `isOneOf` resolver with its own
        for type_ in schema["__schema"]["types"]:
            if type_["kind"] == "INPUT_OBJECT" and "isOneOf" in type_:
                type_["isOneOf"] = cast(graphql.GraphQLInputObjectType, document.type_map[type_["name"]]).is_one_of
    except Exception as exc:
        try:
            schema = load_json(data)
            if not is_introspection_result(schema):
                _on_invalid_schema(exc)
        except json.JSONDecodeError:
            _on_invalid_schema(exc, extras=[entry for entry in str(exc).splitlines() if entry])
        except TooDeeplyNested as nested:
            _on_invalid_schema(nested, extras=[str(nested)])
    return from_dict(schema, config=config)


def from_dict(schema: dict[str, Any], *, config: SchemathesisConfig | None = None) -> GraphQLSchema:
    """Load GraphQL schema from a dictionary containing introspection result.

    Args:
        schema: Dictionary containing GraphQL introspection result or wrapped in 'data' key
        config: Custom configuration. If `None`, uses auto-discovered config

    Example:
        ```python
        import schemathesis

        # From introspection result
        introspection = {
            "__schema": {
                "types": [...],
                "queryType": {"name": "Query"},
                # ... rest of introspection result
            }
        }
        schema = schemathesis.graphql.from_dict(introspection)

        # From GraphQL response format (with 'data' wrapper)
        response_data = {
            "data": {
                "__schema": {
                    "types": [...],
                    "queryType": {"name": "Query"}
                }
            }
        }
        schema = schemathesis.graphql.from_dict(response_data)
        ```

    """
    return _from_dict(schema, config=config)


def is_introspection_result(document: object) -> bool:
    """Whether `document` is a GraphQL introspection result, bare or wrapped in `data`."""
    if isinstance(document, dict) and isinstance(document.get("data"), dict):
        document = document["data"]
    return isinstance(document, dict) and "__schema" in document


def _from_dict(schema: dict[str, Any], *, config: SchemathesisConfig | None, app: Any = None) -> GraphQLSchema:
    from schemathesis.specs.graphql.schemas import GraphQLSchema

    if "data" in schema:
        schema = schema["data"]

    def build(project_config: ProjectConfig) -> GraphQLSchema:
        instance = GraphQLSchema(schema, config=project_config, app=app)
        wfc.setup_auth(instance, project_config, LoaderErrorKind.GRAPHQL_INVALID_SCHEMA)
        return instance

    return load_with_hooks(schema, config, build)


def _introspect(fetch: Callable[[dict[str, Any]], Any], kwargs: dict[str, Any], location: str) -> Any:
    if "json" in kwargs:
        return fetch(kwargs)
    try:
        schema = fetch({**kwargs, "json": {"query": get_introspection_query()}})
        if not (isinstance(schema, dict) and schema.get("errors")):
            return schema
    except LoaderError as exc:
        if exc.kind != LoaderErrorKind.HTTP_CLIENT_ERROR:
            raise
    # Servers that predate `@oneOf` reject the `isOneOf` field
    schema = fetch({**kwargs, "json": {"query": get_introspection_query(one_of=False)}})
    return _check_introspection_result(schema, location)


def _check_introspection_result(schema: Any, location: str) -> Any:
    if isinstance(schema, dict) and schema.get("errors") and not schema.get("data"):
        messages = [error["message"] for error in schema["errors"] if isinstance(error, dict) and "message" in error]
        reason = f": {'; '.join(messages)}" if messages else ""
        raise LoaderError(
            LoaderErrorKind.GRAPHQL_INVALID_SCHEMA,
            f"GraphQL introspection failed{reason}. If the server has introspection disabled, save the schema "
            f"as an SDL file and run `schemathesis run schema.graphql --url {location}`",
        )
    return schema


@lru_cache
def get_introspection_query(one_of: bool = True) -> str:
    import graphql

    try:
        return graphql.get_introspection_query(one_of=one_of)
    except TypeError:  # pragma: no cover
        # graphql-core < 3.2.7 has no `@oneOf` support
        return graphql.get_introspection_query()


@lru_cache
def get_introspection_query_ast() -> DocumentNode:
    import graphql

    query = get_introspection_query()
    return graphql.parse(query)


R = TypeVar("R")


def extract_schema_from_response(response: R, callback: Callable[[R], Any]) -> dict[str, Any]:
    try:
        decoded = callback(response)
    except json.JSONDecodeError as exc:
        raise LoaderError(
            LoaderErrorKind.UNEXPECTED_CONTENT_TYPE,
            "Received unsupported content while expecting a JSON payload for GraphQL",
        ) from exc
    except TooDeeplyNested as exc:
        _on_invalid_schema(exc, extras=[str(exc)])
    return decoded


def _on_invalid_schema(exc: Exception, extras: list[str] | None = None) -> NoReturn:
    raise LoaderError(
        LoaderErrorKind.GRAPHQL_INVALID_SCHEMA,
        "The provided API schema does not appear to be a valid GraphQL schema",
        extras=extras or [],
    ) from exc
