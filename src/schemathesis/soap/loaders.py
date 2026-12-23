from __future__ import annotations

import importlib
import io
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from os import PathLike
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from schemathesis import wfc
from schemathesis.config import SchemathesisConfig
from schemathesis.core.app_output import inside_application
from schemathesis.core.errors import LoaderError, LoaderErrorKind
from schemathesis.core.loaders import load_from_url, prepare_request_kwargs, raise_for_status, require_relative_url
from schemathesis.hooks import load_with_hooks
from schemathesis.python import django, wsgi

if TYPE_CHECKING:
    import requests

    from schemathesis.config import ProjectConfig
    from schemathesis.specs.soap.schemas import SoapSchema
    from schemathesis.specs.soap.wsdl import RemoteDocument

EXTRA_HINT = "Loading WSDL documents requires the `soap` extra: `pip install 'schemathesis[soap]'`"
# Request settings for every host. The others can identify the user, so only the host the WSDL came from gets them.
CONNECTION_SETTINGS = ("proxies", "timeout", "verify")
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 30


@dataclass(slots=True)
class _Reply:
    content: bytes
    # Target of a redirect.
    location: str | None


def require_extra() -> None:
    """Raise `ImportError` naming the `soap` extra if its package is missing."""
    try:
        importlib.import_module("xmlschema")
    except ImportError as exc:
        raise ImportError(EXTRA_HINT) from exc


def from_url(
    url: str, *, config: SchemathesisConfig | None = None, wait_for_schema: float | None = None, **kwargs: Any
) -> SoapSchema:
    """Load a SOAP service from the URL of its WSDL.

    Args:
        url: Full URL to the WSDL document
        config: Custom configuration. If `None`, uses auto-discovered config
        wait_for_schema: Maximum time in seconds to wait for the document to be available
        **kwargs: Additional parameters passed to `requests.get()` (headers, timeout, auth, etc.).

    Example:
        ```python
        import schemathesis

        schema = schemathesis.soap.from_url("http://localhost:8080/orders?wsdl")
        ```

    """
    import requests

    if config is None:
        config = SchemathesisConfig.discover()
    if wait_for_schema is None:
        wait_for_schema = config.wait_for_schema
    kwargs = {**config.projects.get_default().schema_request_kwargs(), **kwargs}
    # Links to the same host do not repeat the credentials of the given URL.
    user, password = requests.utils.get_auth_from_url(url)
    if user:
        kwargs.setdefault("auth", (user, password))

    def fetch(target: str) -> RemoteDocument:
        # A session keeps cookies set by redirects.
        with requests.Session() as session:

            def send(address: str) -> _Reply:
                settings = dict(kwargs if _is_same_host(url, address) else _connection_settings(kwargs))
                if address != target:
                    # The server puts everything it needs into the redirect target.
                    settings.pop("params", None)
                wait = wait_for_schema if address == url else None
                return _send(session.get, address, wait_for_schema=wait, **settings)

            return _follow_redirects(target, send)

    return _load(url, fetch=fetch, config=config, location=url)


def from_path(path: PathLike | str, *, config: SchemathesisConfig | None = None) -> SoapSchema:
    """Load a SOAP service from a WSDL file.

    Args:
        path: File path to the WSDL document
        config: Custom configuration. If `None`, uses auto-discovered config

    Example:
        ```python
        import schemathesis

        schema = schemathesis.soap.from_path("./orders.wsdl")
        ```

    """
    return _from_path(path, config=config)


def _from_path(path: PathLike | str, *, config: SchemathesisConfig | None, app: Any = None) -> SoapSchema:
    if config is None:
        config = SchemathesisConfig.discover()
    source = Path(path).absolute()
    # An unreadable file is not an invalid document.
    with source.open("rb"):
        pass
    return _load(
        source,
        fetch=_remote_fetch(config),
        config=config,
        location=source.as_uri(),
        app=app,
    )


def from_file(file: IO[str] | IO[bytes] | str | bytes, *, config: SchemathesisConfig | None = None) -> SoapSchema:
    """Load a SOAP service from a file-like object or a string with its WSDL.

    Args:
        file: File-like object or raw string containing the WSDL document
        config: Custom configuration. If `None`, uses auto-discovered config

    Example:
        ```python
        import schemathesis

        with open("orders.wsdl", "rb") as wsdl:
            schema = schemathesis.soap.from_file(wsdl)
        ```

    """
    if config is None:
        config = SchemathesisConfig.discover()
    data = file if isinstance(file, (str, bytes)) else file.read()
    # Text is already decoded, whatever encoding its XML declaration names.
    source = io.StringIO(data) if isinstance(data, str) else io.BytesIO(data)
    return _load(source, fetch=_remote_fetch(config), config=config, location=None)


def from_wsgi(path: str, app: Any, *, config: SchemathesisConfig | None = None, **kwargs: Any) -> SoapSchema:
    """Load a SOAP service from a WSGI application that serves its WSDL.

    Args:
        path: Relative URL path to the WSDL document (e.g., "/orders?wsdl")
        app: WSGI application instance
        config: Custom configuration. If `None`, uses auto-discovered config
        **kwargs: Additional request parameters passed to the WSGI test client

    Example:
        ```python
        import schemathesis

        schema = schemathesis.soap.from_wsgi("/orders?wsdl", app)
        ```

    """
    require_relative_url(path)
    prepare_request_kwargs(kwargs)
    if config is None:
        config = SchemathesisConfig.discover()
    client = wsgi.get_client(app)
    remote = _remote_sender(config)

    def send(target: str) -> _Reply:
        if not _is_same_host(f"http://{wsgi.HOST}", target):
            return remote(target)
        parts = urlsplit(target)
        with inside_application():
            response = client.get(path=f"{parts.path}?{parts.query}" if parts.query else parts.path, **kwargs)
        with django.explain_disallowed_host(app, host=wsgi.HOST):
            raise_for_status(response)
        location = response.headers.get("Location") if response.status_code in REDIRECT_STATUSES else None
        return _Reply(content=response.get_data(), location=location)

    return _load(
        f"http://{wsgi.HOST}{path}", fetch=partial(_follow_redirects, send=send), config=config, location=path, app=app
    )


def from_asgi(path: str, app: Any, *, config: SchemathesisConfig | None = None, **kwargs: Any) -> SoapSchema:
    """Load a SOAP service from an ASGI application that serves its WSDL.

    Args:
        path: Relative URL path to the WSDL document (e.g., "/orders?wsdl")
        app: ASGI application instance
        config: Custom configuration. If `None`, uses auto-discovered config
        **kwargs: Additional request parameters passed to the ASGI test client

    Example:
        ```python
        import schemathesis

        schema = schemathesis.soap.from_asgi("/orders?wsdl", app)
        ```

    """
    from schemathesis.python import asgi

    require_relative_url(path)
    if config is None:
        config = SchemathesisConfig.discover()
    remote = _remote_sender(config)

    def send(target: str) -> _Reply:
        if not _is_same_host(f"http://{asgi.HOST}", target):
            return remote(target)
        parts = urlsplit(target)
        relative = f"{parts.path}?{parts.query}" if parts.query else parts.path
        with inside_application(), asgi.get_client(app) as client, django.explain_disallowed_host(app, host=asgi.HOST):
            return _send(client.get, relative, **kwargs)

    return _load(
        f"http://{asgi.HOST}{path}", fetch=partial(_follow_redirects, send=send), config=config, location=path, app=app
    )


def _connection_settings(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if key in CONNECTION_SETTINGS}


def _is_same_host(url: str, other: str) -> bool:
    """Whether credentials for `url` may be sent to `other`."""
    import requests

    # The `requests` stubs leave this method unannotated.
    return not requests.Session().should_strip_auth(url, other)  # type: ignore[no-untyped-call]


def _send(func: Callable[..., requests.Response], url: str, **kwargs: Any) -> _Reply:
    response = load_from_url(func, url=url, **{**kwargs, "allow_redirects": False})
    return _Reply(content=response.content, location=response.headers.get("Location") if response.is_redirect else None)


def _follow_redirects(url: str, send: Callable[[str], _Reply]) -> RemoteDocument:
    """Download a document, choosing request settings anew for the host of each redirect."""
    from schemathesis.specs.soap.wsdl import RemoteDocument

    address = url
    for _ in range(MAX_REDIRECTS + 1):
        reply = send(address)
        if reply.location is None:
            return RemoteDocument(content=reply.content, url=address)
        address = urljoin(address, reply.location)
    raise LoaderError(LoaderErrorKind.NETWORK_OTHER, f"Exceeded {MAX_REDIRECTS} redirects", url=url)


def _remote_sender(config: SchemathesisConfig) -> Callable[[str], _Reply]:
    """Request documents a WSDL refers to on other hosts, with the configured TLS and proxy settings only."""
    import requests

    settings = _connection_settings(config.projects.get_default().schema_request_kwargs())
    return partial(_send, requests.get, **settings)


def _remote_fetch(config: SchemathesisConfig) -> Callable[[str], RemoteDocument]:
    return partial(_follow_redirects, send=_remote_sender(config))


def _load(
    source: io.StringIO | io.BytesIO | str | Path,
    *,
    fetch: Callable[[str], RemoteDocument],
    config: SchemathesisConfig,
    location: str | None,
    app: Any = None,
) -> SoapSchema:
    require_extra()
    from schemathesis.specs.soap import wsdl
    from schemathesis.specs.soap.schemas import SoapSchema

    try:
        definitions = wsdl.read(source, fetch=fetch)
    except wsdl.InvalidWsdl as exc:
        raise LoaderError(
            LoaderErrorKind.WSDL_INVALID_DOCUMENT,
            "The provided document does not appear to be a valid WSDL 1.1 description",
            extras=[entry for entry in str(exc).splitlines() if entry.strip()],
        ) from exc
    if not definitions.operations:
        raise LoaderError(
            LoaderErrorKind.WSDL_INVALID_DOCUMENT, "The WSDL document has no SOAP 1.1 or SOAP 1.2 binding over HTTP"
        )
    services: dict[str, list[str]] = {}
    for operation in wsdl.tested_operations(definitions):
        services.setdefault(operation.owner, []).append(operation.name)
    raw_schema = {"info": {"title": definitions.name}, "services": services}

    def build(project_config: ProjectConfig) -> SoapSchema:
        schema = SoapSchema(raw_schema, config=project_config, app=app, location=location, definitions=definitions)
        wfc.setup_auth(schema, project_config, LoaderErrorKind.WSDL_INVALID_DOCUMENT)
        return schema

    return load_with_hooks(raw_schema, config, build)
