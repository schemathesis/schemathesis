from __future__ import annotations

from typing import TYPE_CHECKING

from schemathesis import errors, graphql, grpc, openapi, pytest, python, soap, stateful
from schemathesis.auths import AuthContext, AuthProvider, auth
from schemathesis.checks import CheckContext, CheckFunction, CheckResult, check
from schemathesis.config import SchemathesisConfig as Config
from schemathesis.core.deserialization import DeserializationContext, deserializer
from schemathesis.core.errors import MIGRATION_GUIDE_URL
from schemathesis.core.transport import CallOutcome, Response
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.generation import GenerationMode
from schemathesis.generation.case import Case
from schemathesis.generation.metrics import MetricContext, MetricFunction, metric
from schemathesis.hooks import HookContext, extension, hook
from schemathesis.registrations import scoped_extensions
from schemathesis.schemas import APIOperation, BaseSchema
from schemathesis.transport import SerializationContext, serializer

__version__ = SCHEMATHESIS_VERSION

_REMOVED_IN_V4 = {
    "from_asgi": "Use `schemathesis.openapi.from_asgi` instead.",
    "from_dict": "Use `schemathesis.openapi.from_dict` instead.",
    "from_file": "Use `schemathesis.openapi.from_file` instead.",
    "from_path": "Use `schemathesis.openapi.from_path` instead.",
    "from_wsgi": "Use `schemathesis.openapi.from_wsgi` instead.",
    "from_uri": "Use `schemathesis.openapi.from_url` instead.",
    "from_pytest_fixture": "Use `schemathesis.pytest.from_fixture` instead.",
    "from_aiohttp": "It has no replacement.",
    "register_check": "Use `schemathesis.check` instead.",
    "register_target": "Use `schemathesis.metric` instead.",
    "register_string_format": "Use `schemathesis.openapi.format` instead.",
    "GenericResponse": "Use `schemathesis.Response` instead.",
    "GenerationConfig": "Use `schemathesis.toml` instead.",
    "HeaderConfig": "Use `schemathesis.toml` instead.",
    "runner": "It has no replacement.",
    "DataGenerationMethod": "Use `schemathesis.GenerationMode` instead.",
    "target": "Use `schemathesis.metric` instead.",
    "TargetContext": "Use `schemathesis.MetricContext` instead.",
}

# Hidden from type checkers, so they still report unknown attributes
if not TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        hint = _REMOVED_IN_V4.get(name)
        if hint is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        raise AttributeError(
            f"Schemathesis 4 removed `schemathesis.{name}`. {hint} See the migration guide: {MIGRATION_GUIDE_URL}"
        )


__all__ = [
    "__version__",
    "Case",
    "Response",
    "CallOutcome",
    "APIOperation",
    "BaseSchema",
    "Config",
    "GenerationMode",
    "stateful",
    "errors",
    "openapi",
    "graphql",
    "grpc",
    "soap",
    "pytest",
    "python",
    "hook",
    "HookContext",
    "extension",
    "scoped_extensions",
    "check",
    "CheckContext",
    "CheckFunction",
    "CheckResult",
    "auth",
    "AuthContext",
    "AuthProvider",
    "metric",
    "MetricContext",
    "MetricFunction",
    "deserializer",
    "DeserializationContext",
    "serializer",
    "SerializationContext",
]
