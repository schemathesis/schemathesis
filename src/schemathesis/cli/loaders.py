"""Automatic detection and loading of OpenAPI, GraphQL, gRPC and SOAP schemas."""

from __future__ import annotations

import importlib
import inspect
import os
import re
import sys
import warnings
from codecs import BOM_UTF8
from collections.abc import Callable, Iterable
from contextlib import suppress
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl

import click

from schemathesis import auths, graphql, grpc, openapi, soap
from schemathesis.cli.constants import MISSING_BASE_URL_MESSAGE
from schemathesis.cli.events import LoadingFinished, LoadingStarted
from schemathesis.cli.ext.fs import describe_path_error
from schemathesis.cli.validation import validate_tls_verify
from schemathesis.config import ProjectConfig, ReportFormat
from schemathesis.core import Specification, SpecificationFeature
from schemathesis.core.app_output import inside_application
from schemathesis.core.errors import (
    HookExecutionError,
    IncorrectUsage,
    InvalidSchema,
    LoaderError,
    LoaderErrorKind,
    format_exception,
)
from schemathesis.core.fs import file_exists
from schemathesis.engine.events import EventGenerator, FatalError, Interrupted
from schemathesis.grpc.loaders import BUILD_HINT
from schemathesis.wfc.errors import WFCError

if TYPE_CHECKING:
    from types import ModuleType

    from schemathesis.engine import events
    from schemathesis.schemas import BaseSchema

GRPC_HTTP_REPORTS_MESSAGE = (
    "HAR, VCR, WFC, pytest and GitLab reports describe HTTP/1.1 requests and are not available for gRPC targets"
)
GRPC_WFC_AUTH_MESSAGE = (
    "Web Fuzzing Commons authentication (`--auth-wfc`, `[auth.wfc]`) is not available for gRPC targets"
)
GRPC_APP_MESSAGE = "`--app` works with Open API and GraphQL schemas, not with gRPC"
GRPC_REQUESTS_AUTH_MESSAGE = (
    "`requests` auth objects are not supported for gRPC targets; "
    "pass credentials as headers, basic auth or an `@schemathesis.auth()` class"
)
WFC_REPORT_MESSAGE = "WFC reports describe REST endpoints and are only available for Open API schemas"
# Reports that need a specification feature, checked in order, with the refusal for a schema that lacks it.
_REPORT_FEATURES: tuple[tuple[SpecificationFeature, tuple[ReportFormat, ...], str], ...] = (
    (
        SpecificationFeature.HTTP_REPORTS,
        (ReportFormat.HAR, ReportFormat.VCR, ReportFormat.WFC, ReportFormat.PYTEST, ReportFormat.GITLAB),
        GRPC_HTTP_REPORTS_MESSAGE,
    ),
    (SpecificationFeature.WFC_REPORTS, (ReportFormat.WFC,), WFC_REPORT_MESSAGE),
)
# Query parameters SOAP servers publish their WSDL under.
WSDL_PARAMETERS = ("wsdl", "singlewsdl")
WSDL_NAMESPACE_MARKER = b"http://schemas.xmlsoap.org/wsdl/"
# How much of a file is read to tell whether it is a WSDL document.
WSDL_DETECTION_SIZE = 4096
GRPC_DESCRIPTOR_SET_EXTENSIONS = (".binpb", ".pb", ".protoset")
TEXT_SCHEMA_EXTENSIONS = (".json", ".yaml", ".yml")
# The version key of an Open API document. An indented one without quotes could be a GraphQL field.
OPENAPI_VERSION_KEY_RE = re.compile(r"""^(?:openapi|swagger)\s*:|["'](?:openapi|swagger)["']\s*:""", re.MULTILINE)
PROTO_FILE_MESSAGE = f"Schemathesis reads descriptor sets, not `.proto` files. {BUILD_HINT} and run `schemathesis run api.binpb --url URL`"


def into_event_stream(
    *,
    location: str,
    config: ProjectConfig,
    filter_set: dict[str, Any],
    engine_callback: Callable[[BaseSchema], Iterable[events.EngineEvent]],
) -> EventGenerator:
    validate_tls_verify(config.tls_verify)
    # Checked before any report handler creates its file.
    modules = _candidate_modules(location)
    if modules == (soap,):
        _require_extra(soap.loaders.require_extra)
    elif modules == (grpc,):
        if config.app is not None:
            raise click.UsageError(GRPC_APP_MESSAGE)
        _refuse_unsupported_reports(config, Specification.grpc(version=""))
        if config.auth.wfc is not None:
            raise click.UsageError(GRPC_WFC_AUTH_MESSAGE)
        if any(
            isinstance(provider, auths.SelectiveAuthProvider) and isinstance(provider.provider, auths.RequestsAuth)
            for provider in auths.GLOBAL_AUTH_STORAGE.providers
        ):
            raise click.UsageError(GRPC_REQUESTS_AUTH_MESSAGE)
        _require_extra(grpc.loaders.require_extra)
    if location.endswith(".proto") and file_exists(location):
        raise click.UsageError(PROTO_FILE_MESSAGE)
    return _event_stream(location=location, config=config, filter_set=filter_set, engine_callback=engine_callback)


def _require_extra(check: Callable[[], None]) -> None:
    try:
        check()
    except ImportError as exc:
        raise click.ClickException(str(exc)) from None


def _refuse_unsupported_reports(config: ProjectConfig, specification: Specification) -> None:
    for feature, formats, message in _REPORT_FEATURES:
        if not specification.supports_feature(feature) and any(
            config.reports.get(report_format).enabled for report_format in formats
        ):
            raise click.UsageError(message)


def _event_stream(
    *,
    location: str,
    config: ProjectConfig,
    filter_set: dict[str, Any],
    engine_callback: Callable[[BaseSchema], Iterable[events.EngineEvent]],
) -> EventGenerator:
    # The engine talks to handlers through events, so schema loading emits its own events too.
    loading_started = LoadingStarted(location=location)
    yield loading_started

    try:
        schema = load_schema(location=location, config=config)
        _refuse_unsupported_reports(config, schema.specification)
        # An explicitly configured base URL includes its own path, so the origin only applies without one.
        if schema.config.origin is not None and schema.config.base_url is None:
            schema.config.base_url = schema.config.origin.rstrip("/") + schema.base_path.rstrip("/")
        # Schemas select operations through a `FilterSet` combining config file filters and CLI options, not the config.
        schema.filter_set = schema.config.operations.create_filter_set(**filter_set)
        if file_exists(location) and schema.config.base_url is None and schema.app is None:
            message = MISSING_BASE_URL_MESSAGE
            declared = schema.declared_base_url
            if declared is not None:
                message += (
                    f"\nYour schema declares a server at {declared} - pass `--url {declared}` if that is your target."
                )
            raise click.UsageError(message)
        base_url = schema.get_base_url()
    except IncorrectUsage as exc:
        raise click.UsageError(str(exc)) from None
    except ImportError as exc:
        # A loader that needs an optional extra names it in the message.
        raise click.ClickException(str(exc)) from None
    except KeyboardInterrupt:
        yield Interrupted(phase=None)
        return
    except (LoaderError, HookExecutionError) as exc:
        yield FatalError(exception=exc)
        return
    except InvalidSchema as exc:
        yield FatalError(exception=LoaderError(LoaderErrorKind.OPEN_API_INVALID_SCHEMA, exc.message))
        return

    yield LoadingFinished.from_schema(
        schema, location=location, start_time=loading_started.timestamp, base_url=base_url
    )

    try:
        yield from engine_callback(schema)
    except Exception as exc:
        yield FatalError(exception=exc)


def load_schema(location: str, config: ProjectConfig) -> BaseSchema:
    """Load API schema automatically based on the provided configuration."""
    if file_exists(location):
        _ensure_readable(location)
    if config.app is None:
        return _try_load_schema(location, config, _candidate_modules(location))
    with inside_application():
        app = load_app(config.app)
    return _try_load_schema(location, config, _candidate_modules(location), app)


def _ensure_readable(location: str) -> None:
    try:
        open(location, "rb").close()
    except OSError as exc:
        raise LoaderError(
            LoaderErrorKind.UNREADABLE_FILE, "Could not read the API schema file", extras=[describe_path_error(exc)]
        ) from exc


def load_app(path: str) -> object:
    """Import the application at `module:attribute`."""
    module_name, _, attribute = path.partition(":")
    if not module_name or not attribute:
        raise click.UsageError(f"Invalid `--app` value `{path}`: expected `module:attribute`, e.g. `project.asgi:app`")
    # Applications often live in the working directory, which is not always importable
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.append(cwd)
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name == module_name:
            raise click.UsageError(f"Can not import `{module_name}` from `--app={path}`: no such module") from None
        # The import machinery's own frames say nothing about the application
        trace = exc.__traceback__
        while trace is not None and (
            "importlib" in trace.tb_frame.f_code.co_filename or trace.tb_frame.f_code is load_app.__code__
        ):
            trace = trace.tb_next
        details = format_exception(exc.with_traceback(trace), with_traceback=True)
        raise click.UsageError(f"Can not import `{module_name}` from `--app={path}`:\n\n{details}") from None
    try:
        app = getattr(module, attribute)
    except AttributeError:
        raise click.UsageError(f"Module `{module_name}` from `--app={path}` has no attribute `{attribute}`") from None
    if _is_factory(app):
        try:
            app = app()
        except Exception as exc:
            details = format_exception(exc, with_traceback=True, skip_frames=1)
            raise click.UsageError(
                f"`{attribute}` from `--app={path}` failed to create the app:\n\n{details}"
            ) from None
    if not callable(app):
        raise click.UsageError(
            f"`{attribute}` from `--app={path}` is not an ASGI or WSGI application, got `{type(app).__name__}`"
        )
    return app


def _is_factory(app: object) -> bool:
    """Whether calling `app` with nothing builds the application: ASGI and WSGI apps need arguments."""
    if not callable(app):
        return False
    try:
        signature = inspect.signature(app)
    except (TypeError, ValueError):
        return False
    return all(
        parameter.default is not parameter.empty or parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
        for parameter in signature.parameters.values()
    )


def _candidate_modules(location: str) -> tuple[ModuleType, ...]:
    """Loader modules to try for `location`, most likely first."""
    if is_wsdl_location(location):
        # Any server can have a query parameter with this name.
        return (soap,) if _is_wsdl_path(location) or file_exists(location) else (soap, openapi)
    if is_grpc_location(location):
        return (grpc,)
    if is_openapi_file(location):
        return (openapi,)
    if is_probably_graphql(location):
        return (graphql, openapi)
    return (openapi, graphql)


def should_try_more(exc: LoaderError, location: str) -> bool:
    """Determine if alternative schema loading should be attempted."""
    import requests
    from yaml.reader import ReaderError

    if (isinstance(exc.__cause__, ReaderError) and "characters are not allowed" in str(exc.__cause__)) or (
        isinstance(exc.__cause__, JSONDecodeError)
        and ('"swagger"' in exc.__cause__.doc or '"openapi"' in exc.__cause__.doc)
    ):
        return False

    # GraphQL definitions are not stored in JSON or YAML files, so a syntax error there is the actual problem
    if (
        exc.kind == LoaderErrorKind.SYNTAX_ERROR
        and location.lower().endswith(TEXT_SCHEMA_EXTENSIONS)
        and file_exists(location)
    ):
        return False

    if exc.kind == LoaderErrorKind.SYNTAX_ERROR and file_exists(location) and _has_openapi_version_key(location):
        return False

    # A connection failure would fail other loaders too
    return not isinstance(exc.__cause__, requests.exceptions.ConnectionError) and exc.kind not in (
        LoaderErrorKind.OPEN_API_INVALID_SCHEMA,
        LoaderErrorKind.OPEN_API_UNSPECIFIED_VERSION,
        LoaderErrorKind.OPEN_API_UNSUPPORTED_VERSION,
    )


def _has_openapi_version_key(location: str) -> bool:
    with open(location, encoding="utf-8-sig") as file:
        return OPENAPI_VERSION_KEY_RE.search(file.read()) is not None


def detect_loader(location: str, module: Any) -> Callable:
    if file_exists(location):
        return module.from_path
    return module.from_url


def _try_load_schema(
    location: str, config: ProjectConfig, modules: tuple[ModuleType, ...], app: object = None
) -> BaseSchema:
    """Load with the first module, falling back to the rest in order."""
    from urllib3.exceptions import InsecureRequestWarning

    first, *rest = modules
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", InsecureRequestWarning)
        try:
            return _load_schema(location, config, first, app)
        except ImportError as exc:
            # The location only looks like it needs the missing package.
            for module in rest:
                with suppress(LoaderError):
                    return _load_schema(location, config, module, app)
            raise exc
        except LoaderError as exc:
            is_unrecognized_file = file_exists(location) and exc.kind in (
                LoaderErrorKind.OPEN_API_INVALID_SCHEMA,
                LoaderErrorKind.OPEN_API_UNSPECIFIED_VERSION,
            )
            if should_try_more(exc, location) or is_unrecognized_file:
                for module in rest:
                    try:
                        return _load_schema(location, config, module, app)
                    except Exception as other_exc:
                        # The Open API error is the actual problem unless the file holds a GraphQL schema
                        if is_specific_exception(other_exc) and (
                            not is_unrecognized_file or isinstance(other_exc.__cause__, WFCError)
                        ):
                            raise other_exc
            raise exc


def _load_schema(location: str, config: ProjectConfig, module: Any, app: object = None) -> BaseSchema:
    """Unified schema loader for OpenAPI, GraphQL, and gRPC."""
    if app is not None:
        if file_exists(location):
            if module is graphql:
                raise click.UsageError("A GraphQL `--app` needs the path it serves GraphQL at, e.g. `/graphql`")
            if module is soap:
                return soap.loaders._from_path(location, config=config._parent, app=app)
            return openapi.loaders._from_path(location, config=config._parent, app=app)
        from schemathesis.transport import is_asgi_app

        loader = module.from_asgi if is_asgi_app(app) else module.from_wsgi
        try:
            return loader(location, app, config=config._parent)
        except (LoaderError, HookExecutionError):
            raise
        except Exception as exc:
            raise click.UsageError(
                f"The application failed while serving its schema at `{location}`: {type(exc).__name__}: {exc}"
            ) from None
    loader = detect_loader(location, module)

    kwargs: dict = {}
    if loader is module.from_url:
        if config.wait_for_schema is not None:
            kwargs["wait_for_schema"] = config.wait_for_schema
        kwargs.update(config.schema_request_kwargs())

    return loader(location, config=config._parent, **kwargs)


def is_specific_exception(exc: Exception) -> bool:
    """Whether a fallback loader's error is specific enough to report instead of the original one."""
    return (
        isinstance(exc, LoaderError)
        and exc.kind == LoaderErrorKind.GRAPHQL_INVALID_SCHEMA
        # In some cases it is not clear that the schema is even supposed to be GraphQL, e.g. an empty input
        and "Syntax Error: Unexpected <EOF>." not in exc.extras
    )


def is_probably_graphql(location: str) -> bool:
    """Detect whether it is likely that the given location is a GraphQL endpoint."""
    return location.endswith(("/graphql", "/graphql/", ".graphql", ".gql"))


def is_wsdl_location(location: str) -> bool:
    if file_exists(location):
        if location.lower().endswith(".wsdl"):
            return True
        if location.lower().endswith(TEXT_SCHEMA_EXTENSIONS):
            return False
        try:
            with open(location, "rb") as file:
                head = file.read(WSDL_DETECTION_SIZE)
        except OSError:
            # Loading the schema reports why the file is unreadable.
            return False
        # Schemas in other formats can mention the namespace, but only XML starts with a tag.
        return head.removeprefix(BOM_UTF8).lstrip().startswith(b"<") and WSDL_NAMESPACE_MARKER in head
    return _is_wsdl_path(location) or any(
        name.lower() in WSDL_PARAMETERS for name, _ in parse_qsl(location.partition("?")[2], keep_blank_values=True)
    )


def _is_wsdl_path(location: str) -> bool:
    return location.partition("?")[0].lower().endswith(".wsdl")


def is_grpc_location(location: str) -> bool:
    if location.startswith(("grpc://", "grpcs://")):
        return True
    if not file_exists(location):
        return False
    if location.endswith(GRPC_DESCRIPTOR_SET_EXTENSIONS):
        return True
    # Descriptor sets may have any extension, but JSON and YAML files are text schemas even when malformed.
    return not location.lower().endswith(TEXT_SCHEMA_EXTENSIONS) and _is_binary_file(location)


def _is_binary_file(location: str) -> bool:
    try:
        with open(location, "rb") as file:
            data = file.read()
    except OSError:
        # Loading the schema reports why the file is unreadable.
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return any(byte < 32 and byte not in b"\t\n\r" for byte in data)


def is_openapi_file(location: str) -> bool:
    name = os.path.basename(location).lower()
    return any(name == f"{base}{ext}" for base in ("openapi", "swagger") for ext in TEXT_SCHEMA_EXTENSIONS)
