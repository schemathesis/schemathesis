from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from schemathesis.core import Body, media_types
from schemathesis.core.errors import SerializationNotPossible

if TYPE_CHECKING:
    from schemathesis.core.time_budget import TimeBudget
    from schemathesis.core.transport import Response
    from schemathesis.generation.case import Case


def is_asgi_app(app: object) -> bool:
    """Return True if the app uses ASGI (async) transport."""
    return iscoroutinefunction(app) or (
        hasattr(app, "__call__") and iscoroutinefunction(app.__call__)  # noqa: B004
    )


def get(app: object) -> BaseTransport:
    """Get transport to send the data to the application."""
    if app is None:
        from schemathesis.transport.requests import REQUESTS_TRANSPORT

        return REQUESTS_TRANSPORT
    if is_asgi_app(app):
        from schemathesis.transport.asgi import ASGI_TRANSPORT

        return ASGI_TRANSPORT
    from schemathesis.transport.wsgi import WSGI_TRANSPORT

    return WSGI_TRANSPORT


T = TypeVar("T")


def retry_on_transport_errors(
    call: Callable[[float | tuple[float, float] | None], T],
    *,
    retries: int,
    timeout: float | tuple[float, float] | None,
    time_budget: TimeBudget,
) -> T:
    """Return what `call` returns for a timeout, retrying connection errors and timeouts up to `retries` times.

    No attempt or wait before the next one lasts longer than the time the run has left.
    """
    import requests

    attempt = 0
    while True:
        try:
            with time_budget.limit_request(timeout) as limited:
                return call(limited)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt >= retries:
                raise
            # Exponential backoff capped at 10s.
            time_budget.wait(min(2**attempt, 10))
            attempt += 1


S = TypeVar("S", contravariant=True)


@dataclass(slots=True)
class SerializationContext:
    """Context object passed to serializer functions.

    It provides access to the generated test case and any related metadata.
    """

    case: Case
    """The generated test case."""


Serializer = Callable[[SerializationContext, Body], dict[str, Any]]


class BaseTransport(Generic[S]):
    """Base implementation with serializer registration."""

    def __init__(self) -> None:
        self._serializers: dict[str, Serializer] = {}

    def serialize_case(self, case: Case, **kwargs: Any) -> dict[str, Any]:
        """Prepare the case for sending."""
        raise NotImplementedError

    def send(self, case: Case, *, session: S | None = None, **kwargs: Any) -> Response:
        """Send the case using this transport."""
        raise NotImplementedError

    def _is_startup_error(self, error: Exception) -> bool:
        """Whether the application raised `error` while starting, before it could handle any request."""
        return False

    def serializer(self, *media_types: str) -> Callable[[Serializer], Serializer]:
        """Register a serializer for given media types."""

        def decorator(func: Serializer) -> Serializer:
            for media_type in media_types:
                self._serializers[media_type] = func
            return func

        return decorator

    def unregister_serializer(self, *media_types: str) -> None:
        for media_type in media_types:
            self._serializers.pop(media_type, None)

    def _copy_serializers_from(self, transport: BaseTransport) -> None:
        self._serializers.update(transport._serializers)

    def get_first_matching_media_type(self, media_type: str) -> tuple[str, Serializer] | None:
        return next(self.get_matching_media_types(media_type), None)

    def get_matching_media_types(self, media_type: str) -> Iterator[tuple[str, Serializer]]:
        """Get all registered media types matching the given media type."""
        if media_type == "*/*":
            # Shortcut to avoid comparing all values
            yield from iter(self._serializers.items())
        else:
            main, sub = media_types.parse(media_type)
            # A range like `application/*+json` names a family of types, not a type that can go on the wire
            is_range = main == "*" or "*" in sub
            matched = False
            for registered_media_type, serializer in self._serializers.items():
                target_main, target_sub = media_types.parse(registered_media_type)
                # Try known variations for popular media types and fallback to comparison
                if media_types.same_family(media_type, registered_media_type):
                    if not is_range:
                        matched = True
                        yield media_type, serializer
                    elif main in ("*", target_main):
                        matched = True
                        yield registered_media_type, serializer
                elif media_types.matches_parts((main, sub), (target_main, target_sub)):
                    matched = True
                    yield registered_media_type, serializer
            if not matched and not is_range:
                fallback = None
                if media_types.is_sent_as_text_parts((main, sub)):
                    # Any other textual subtype goes on the wire as text, under the media type the schema declares
                    fallback = self._serializers.get("text/plain")
                elif main == "multipart":
                    # Any other multipart subtype follows the syntax of `multipart/mixed`, under the declared media type
                    fallback = self._serializers.get("multipart/mixed")
                if fallback is not None:
                    yield media_type, fallback

    def _resolve_serializer(self, input_media_type: str) -> tuple[str, Serializer]:
        """Find the concrete media type to send and the serializer that encodes the body for it."""
        pair = self.get_first_matching_media_type(input_media_type)
        if pair is None:
            # This media type is set manually. Otherwise, it should have been rejected during the data generation
            raise SerializationNotPossible.for_media_type(input_media_type)
        return pair


_Serializer = Callable[[SerializationContext, Any], bytes | None]


class SerializerRegistry:
    """Registry for serializers with aliasing support."""

    def __call__(self, *media_types: str) -> Callable[[_Serializer], None]:
        """Register a serializer for specified media types on HTTP, ASGI, and WSGI transports.

        Args:
            *media_types: One or more MIME types (e.g., "application/json") this serializer handles.

        Returns:
            A decorator that wraps a function taking `(ctx: SerializationContext, value: Any)` and returning `bytes` for serialized body and `None` for omitting request body.

        Example:
            ```python
            @schemathesis.serializer("text/csv")
            def csv_serializer(ctx, value):
                # Convert value to CSV bytes
                return csv_bytes
            ```

        """

        def register(func: _Serializer) -> None:
            def inner(ctx: SerializationContext, value: Any) -> dict[str, bytes]:
                result = {}
                serialized = func(ctx, value)
                if serialized is not None:
                    result["data"] = serialized
                return result

            register_serializer(inner, *media_types)

        return register

    def alias(self, target: str | list[str], source: str) -> None:
        """Reuse an existing serializer for additional media types.

        Register alias(es) for a built-in or previously registered serializer without
        duplicating implementation.

        Args:
            target: Media type(s) to register as aliases
            source: Existing media type whose serializer to reuse

        Raises:
            ValueError: If source media type has no registered serializer
            ValueError: If target is empty

        Example:
            ```python
            # Reuse built-in YAML serializer for custom media type
            schemathesis.serializer.alias("application/custom+yaml", "application/yaml")

            # Reuse built-in JSON serializer for vendor-specific type
            schemathesis.serializer.alias("application/vnd.api+json", "application/json")

            # Register multiple aliases at once
            schemathesis.serializer.alias(
                ["application/jsonrequest", "application/json-rpc"],
                "application/json"
            )
            ```

        """
        from schemathesis.transport.requests import REQUESTS_TRANSPORT

        if not source:
            raise ValueError("Source media type cannot be empty")

        targets = [target] if isinstance(target, str) else target

        if not targets or any(not t for t in targets):
            raise ValueError("Target media type cannot be empty")

        # Get serializer from source (use requests transport as reference)
        pair = REQUESTS_TRANSPORT.get_first_matching_media_type(source)
        if pair is None:
            raise ValueError(f"No serializer found for media type: {source}")

        _, serializer_func = pair

        register_serializer(serializer_func, *targets)


def http_transports() -> tuple[BaseTransport, ...]:
    """Built-in transports that share registered serializers."""
    from schemathesis.transport.asgi import ASGI_TRANSPORT
    from schemathesis.transport.requests import REQUESTS_TRANSPORT
    from schemathesis.transport.wsgi import WSGI_TRANSPORT

    return (ASGI_TRANSPORT, REQUESTS_TRANSPORT, WSGI_TRANSPORT)


def register_serializer(func: Serializer, *media_types: str) -> None:
    """Register `func` for `media_types` on every built-in transport."""
    for transport in http_transports():
        transport.serializer(*media_types)(func)


serializer = SerializerRegistry()
serializer.__doc__ = """Registry for serializers with decorator and aliasing support.

Use as a decorator to register custom serializers:

    @schemathesis.serializer("text/csv")
    def csv_serializer(ctx, value):
        # Convert value to CSV bytes
        return csv_bytes

Or use the alias method to reuse built-in serializers:

    schemathesis.serializer.alias("application/custom+yaml", "application/yaml")
"""
