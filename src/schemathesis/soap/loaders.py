from __future__ import annotations

import importlib
import io
from collections.abc import Callable
from functools import partial
from os import PathLike
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import urljoin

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
# WSDLs often import schemas from public sites, which must not receive the credentials of the tested API.
CONNECTION_SETTINGS = ("proxies", "timeout", "verify")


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

    from schemathesis.transport.requests import request_schema

    if config is None:
        config = SchemathesisConfig.discover()
    if wait_for_schema is None:
        wait_for_schema = config.wait_for_schema
    kwargs = {**config.projects.get_default().schema_request_kwargs(), **kwargs}
    user, password = requests.utils.get_auth_from_url(url)
    if user:
        # Links to the same host do not repeat the credentials, and messages should not show them.
        kwargs.setdefault("auth", (user, password))
        url = requests.utils.urldefragauth(url)
    download = partial(_download, partial(request_schema, "GET"), wait_for_schema=wait_for_schema, **kwargs)
    return _load(url, fetch=_fetch_by_host(url, download, kwargs), config=config, location=url)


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
    source = Path(path).absolute()
    # An unreadable file is not an invalid document.
    with source.open("rb"):
        pass
    return _load(source, config=config, location=source.as_uri(), app=app)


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
    data = file if isinstance(file, (str, bytes)) else file.read()
    # Text is already decoded, whatever encoding its XML declaration names.
    source = io.StringIO(data) if isinstance(data, str) else io.BytesIO(data)
    return _load(source, config=config, location=None)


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
    client = wsgi.get_client(app)

    def download(url: str) -> RemoteDocument:
        from schemathesis.specs.soap.wsdl import RemoteDocument

        with inside_application():
            response = client.get(url, follow_redirects=True, **kwargs)
        with django.explain_disallowed_host(app, host=wsgi.HOST):
            raise_for_status(response)
        return RemoteDocument(content=response.get_data(), url=response.request.url)

    return _from_application(path, app, host=wsgi.HOST, download=download, config=config)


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

    def download(url: str) -> RemoteDocument:
        with inside_application(), asgi.get_client(app) as client, django.explain_disallowed_host(app, host=asgi.HOST):
            return _download(client.get, url, **kwargs)

    return _from_application(path, app, host=asgi.HOST, download=download, config=config)


def _from_application(
    path: str, app: Any, *, host: str, download: Callable[[str], RemoteDocument], config: SchemathesisConfig | None
) -> SoapSchema:
    if config is None:
        config = SchemathesisConfig.discover()
    url = urljoin(f"http://{host}", path)
    fetch = _fetch_by_host(url, download, config.projects.get_default().schema_request_kwargs())
    return _load(url, fetch=fetch, config=config, location=path, app=app)


def _download(send: Callable[..., requests.Response], url: str, **kwargs: Any) -> RemoteDocument:
    from schemathesis.specs.soap.wsdl import RemoteDocument

    response = load_from_url(send, url=url, **kwargs)
    return RemoteDocument(content=response.content, url=response.url)


def _remote_download(settings: dict[str, Any]) -> Callable[[str], RemoteDocument]:
    """Download documents from any host, with only the connection settings among `settings`."""
    import requests

    return partial(
        _download, requests.get, **{key: value for key, value in settings.items() if key in CONNECTION_SETTINGS}
    )


def _fetch_by_host(
    url: str, download: Callable[[str], RemoteDocument], settings: dict[str, Any]
) -> Callable[[str], RemoteDocument]:
    """Use `download` for documents on the host of `url`, and only connection settings for the ones on other hosts."""
    import requests

    download_remote = _remote_download(settings)

    def fetch(target: str) -> RemoteDocument:
        # The `requests` stubs leave this method unannotated.
        is_other_host = requests.Session().should_strip_auth(url, target)  # type: ignore[no-untyped-call]
        return download_remote(target) if is_other_host else download(target)

    return fetch


def _load(
    source: io.StringIO | io.BytesIO | Path | str,
    *,
    config: SchemathesisConfig | None,
    location: str | None,
    fetch: Callable[[str], RemoteDocument] | None = None,
    app: Any = None,
) -> SoapSchema:
    require_extra()
    from schemathesis.specs.soap import wsdl
    from schemathesis.specs.soap.configuration import refuse_settings_without_effect
    from schemathesis.specs.soap.schemas import SoapSchema

    if config is None:
        config = SchemathesisConfig.discover()
    if fetch is None:
        fetch = _remote_download(config.projects.get_default().schema_request_kwargs())
    document = fetch(source) if isinstance(source, str) else source
    try:
        definitions = wsdl.read(document, fetch=fetch)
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
    refuse_settings_without_effect(config.projects, definitions.name)
    services: dict[str, list[str]] = {}
    for operation in wsdl.tested_operations(definitions):
        services.setdefault(operation.owner, []).append(operation.name)
    raw_schema = {"info": {"title": definitions.name}, "services": services}

    def build(project_config: ProjectConfig) -> SoapSchema:
        schema = SoapSchema(raw_schema, config=project_config, app=app, location=location, definitions=definitions)
        wfc.setup_auth(schema, project_config, LoaderErrorKind.WSDL_INVALID_DOCUMENT)
        return schema

    return load_with_hooks(raw_schema, config, build)
