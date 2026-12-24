from __future__ import annotations

import importlib
import io
from collections.abc import Callable
from os import PathLike
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from schemathesis.config import SchemathesisConfig
from schemathesis.core.errors import LoaderError, LoaderErrorKind
from schemathesis.core.loaders import load_from_url
from schemathesis.hooks import load_with_hooks

if TYPE_CHECKING:
    from schemathesis.config import ProjectConfig
    from schemathesis.specs.soap.schemas import SoapSchema
    from schemathesis.specs.soap.wsdl import RemoteDocument

EXTRA_HINT = "Loading WSDL documents requires the `soap` extra: `pip install 'schemathesis[soap]'`"
# WSDLs often import schemas from public sites, which must not receive the credentials of the tested API.
CONNECTION_SETTINGS = ("proxies", "verify")


def require_extra() -> None:
    """Raise `ImportError` naming the `soap` extra if its package is missing."""
    try:
        importlib.import_module("xmlschema")
    except ImportError as exc:
        raise ImportError(EXTRA_HINT) from exc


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
    source = Path(path).absolute()
    # An unreadable file is not an invalid document.
    with source.open("rb"):
        pass
    return _load(source, config=config, location=source.as_uri())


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


def _remote_fetch(config: SchemathesisConfig) -> Callable[[str], RemoteDocument]:
    """Download documents a WSDL refers to, with the configured TLS and proxy settings only."""
    import requests

    from schemathesis.specs.soap.wsdl import RemoteDocument

    configured = config.projects.get_default().schema_request_kwargs()
    settings: dict[str, Any] = {key: value for key, value in configured.items() if key in CONNECTION_SETTINGS}

    def fetch(url: str) -> RemoteDocument:
        response = load_from_url(requests.get, url=url, **settings)
        return RemoteDocument(content=response.content, url=response.url)

    return fetch


def _load(
    source: io.StringIO | io.BytesIO | Path, *, config: SchemathesisConfig | None, location: str | None
) -> SoapSchema:
    require_extra()
    from schemathesis.specs.soap import wsdl
    from schemathesis.specs.soap.schemas import SoapSchema

    if config is None:
        config = SchemathesisConfig.discover()
    try:
        definitions = wsdl.read(source, fetch=_remote_fetch(config))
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
        return SoapSchema(raw_schema, config=project_config, location=location, definitions=definitions)

    return load_with_hooks(raw_schema, config, build)
