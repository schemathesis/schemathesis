from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from schemathesis.core.error_feedback.store import Observation
from schemathesis.core.registries import Registry

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation


class ResponseParser(Protocol):
    """Framework-specific extractor of structured signal from a server's 4xx body."""

    priority: int

    def can_parse(self, *, body: object) -> bool:
        """Cheap shape check; the pipeline skips parsers that return `False`."""
        ...  # pragma: no cover

    def parse(
        self,
        *,
        operation: APIOperation,
        body: object,
        case: Case,
    ) -> tuple[Observation, ...]:
        """Observations from the body; `()` means no signal."""
        ...  # pragma: no cover


PARSERS: Registry[type[ResponseParser]] = Registry()


# Bundled parsers self-register on import.
from schemathesis.core.error_feedback.parsers import (  # noqa: F401, E402
    ajv,
    aspnet,
    confluent,
    drf,
    flask_rest,
    go_validator,
    jackson,
    kin_openapi,
    laravel,
    litestar,
    marshmallow,
    pydantic,
    rails,
    restler,
    rust,
    spring,
    symfony,
    zod,
)
