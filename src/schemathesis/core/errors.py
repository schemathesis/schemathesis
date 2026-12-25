"""Base error handling that is not tied to any specific API specification or execution context."""

from __future__ import annotations

import enum
import os
import re
import sysconfig
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from textwrap import indent
from types import TracebackType
from typing import TYPE_CHECKING, Any, NoReturn, TypeGuard
from urllib.parse import urldefrag

from jsonschema_rs import ValidationError

from schemathesis.core.output import truncate_json
from schemathesis.core.text import find_closest_match

if TYPE_CHECKING:
    from requests import PreparedRequest, ReadTimeout, RequestException

    from schemathesis.config import OutputConfig
    from schemathesis.core.jsonschema import BundleError


SCHEMA_ERROR_SUGGESTION = "Ensure that the definition complies with the OpenAPI specification"
SERIALIZERS_DOCUMENTATION_URL = "https://schemathesis.readthedocs.io/en/stable/guides/custom-serializers/"
STATEFUL_TESTING_GUIDE_URL = "https://schemathesis.readthedocs.io/en/stable/guides/stateful-testing/"
MIGRATION_GUIDE_URL = "https://schemathesis.readthedocs.io/en/stable/migration/"
SERIALIZERS_SUGGESTION_MESSAGE = f"Check your schema or add custom serializers: {SERIALIZERS_DOCUMENTATION_URL}"
SERIALIZATION_NOT_POSSIBLE_MESSAGE = f"No supported serializers for media types: {{}}\n{SERIALIZERS_SUGGESTION_MESSAGE}"
SERIALIZATION_FOR_TYPE_IS_NOT_POSSIBLE_MESSAGE = (
    f"Cannot serialize to '{{}}' (unsupported media type)\n{SERIALIZERS_SUGGESTION_MESSAGE}"
)


class SchemathesisError(Exception):
    """Base exception class for all Schemathesis errors."""


class DefinitionKind(enum.StrEnum):
    SCHEMA = "Schema Object"
    SECURITY_SCHEME = "Security Scheme Object"
    RESPONSES = "Responses Object"
    PARAMETER = "Parameter Object"


@dataclass(slots=True)
class SchemaLocation:
    kind: DefinitionKind
    # Hint about where the definition is located
    hint: str | None
    # Open API spec version
    version: str

    @classmethod
    def response_schema(cls, version: str) -> SchemaLocation:
        return cls(kind=DefinitionKind.SCHEMA, hint="in response definition", version=version)

    @classmethod
    def maybe_from_error_path(cls, path: list[str | int], version: str) -> SchemaLocation | None:
        if len(path) == 3 and path[:2] == ["components", "securitySchemes"]:
            return cls(kind=DefinitionKind.SECURITY_SCHEME, hint=f"definition for `{path[2]}`", version=version)
        if len(path) == 3 and path[:2] == ["components", "schemas"]:
            return cls(kind=DefinitionKind.SCHEMA, hint=f"definition for `{path[2]}`", version=version)
        if len(path) == 4 and path[0] == "paths" and path[-1] == "responses":
            return cls(kind=DefinitionKind.RESPONSES, hint=None, version=version)
        if len(path) == 5 and path[0] == "paths" and path[3] == "parameters":
            return cls(kind=DefinitionKind.PARAMETER, hint=f"at index {path[4]}", version=version)

        return None

    @property
    def message(self) -> str:
        message = f"Invalid {self.kind.value}"
        if self.hint is not None:
            message += f" {self.hint}"
        else:
            message += " definition"
        return message

    @property
    def specification_url(self) -> str:
        anchor = {
            DefinitionKind.SCHEMA: "schema-object",
            DefinitionKind.SECURITY_SCHEME: "security-scheme-object",
            DefinitionKind.RESPONSES: "responses-object",
            DefinitionKind.PARAMETER: "parameter-object",
        }[self.kind]
        return f"https://spec.openapis.org/oas/v{self.version}#{anchor}"


class InvalidSchema(SchemathesisError):
    """Indicates errors in API schema validation or processing."""

    def __init__(
        self,
        message: str,
        path: str | None = None,
        method: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.path = path
        self.method = method

    @property
    def label(self) -> str:
        if self.method and self.path:
            return f"{self.method.upper()} {self.path}"
        return self.path or "schema"

    @classmethod
    def from_bundle_error(cls, error: BundleError, location: str, name: str | None = None) -> InvalidSchema:
        if location == "body":
            message = f"Can not generate data for {location}! {error}"
        else:
            message = f"Can not generate data for {location} parameter `{name}`! {error}"
        return InvalidSchema(message)

    @classmethod
    def from_malformed_media_type(
        cls, exc: MalformedMediaType, media_type: str, path: str | None = None, method: str | None = None
    ) -> InvalidSchema:
        return cls(
            message=f"{exc}\n\nLocation:\n    requestBody -> content -> {media_type}",
            path=path,
            method=method,
        )

    @classmethod
    def from_jsonschema_error(
        cls,
        error: ValidationError,
        path: str | None,
        method: str | None,
        config: OutputConfig,
        location: SchemaLocation | None = None,
        location_path: list[str | int] | None = None,
    ) -> InvalidSchema:
        # This default message contains the instance which we already printed
        if "is not valid under any of the schemas" in error.message:
            error_message = "The provided definition doesn't match any of the expected formats or types."
        else:
            error_message = error.message
        return cls._from_raw_components(
            instance_path=error.instance_path,
            location_path=error.instance_path if location_path is None else location_path,
            instance=error.instance,
            error_message=error_message,
            path=path,
            method=method,
            config=config,
            location=location,
        )

    @classmethod
    def _from_raw_components(
        cls,
        *,
        instance_path: list[str | int],
        location_path: list[str | int],
        instance: Any,
        error_message: str,
        path: str | None,
        method: str | None,
        config: OutputConfig,
        location: SchemaLocation | None,
    ) -> InvalidSchema:
        if location is not None:
            message = location.message
        elif instance_path:
            part = instance_path[-1]
            if isinstance(part, int) and len(instance_path) > 1:
                parent = instance_path[-2]
                message = f"Invalid definition for element at index {part} in `{parent}`"
            else:
                message = f"Invalid `{part}` definition"
        else:
            message = "Invalid schema definition"
        error_path = " -> ".join(str(entry) for entry in location_path) or "[root]"
        message += f"\n\nLocation:\n    {error_path}"
        truncated_instance = truncate_json(instance, config=config)
        message += f"\n\nProblematic definition:\n{indent(truncated_instance, '    ')}"
        message += "\n\nError details:\n    "
        message += error_message
        message += "\n\n"
        if location is not None:
            message += f"See: {location.specification_url}"
        else:
            message += SCHEMA_ERROR_SUGGESTION
        return cls(message, path=path, method=method)

    @classmethod
    def from_reference_resolution_error(
        cls, error: RefResolutionError, path: str | None, method: str | None
    ) -> InvalidSchema:
        notes = getattr(error, "__notes__", [])
        # Some exceptions don't have the actual reference in them, hence we add it manually via notes
        reference = str(notes[0])
        message = "Unresolvable reference in the schema"
        # Get the pointer value from "Unresolvable JSON pointer: 'components/UnknownParameter'"
        message += f"\n\nError details:\n    Reference: {reference}"
        # A relative reference points to a remote document when the schema itself has a remote base URI
        if isinstance(error.__cause__, RemoteDocumentError):
            message += f"\n    {error.__cause__}"
        elif not reference.startswith(("http://", "https://", "#/")):
            message += "\n    File reference could not be resolved. Check that the file exists."
        elif reference.startswith(("#/components", "#/definitions")):
            message += "\n    Component does not exist in the schema."
        return cls(message, path=path, method=method)

    def as_failing_test_function(self) -> Callable:
        """Create a test function that will fail.

        This approach allows us to use default pytest reporting style for operation-level schema errors.
        """

        def actual_test(*args: Any, **kwargs: Any) -> NoReturn:
            __tracebackhide__ = True
            raise self

        return actual_test


class RemoteDocumentError(SchemathesisError):
    """Remote reference resolution failed.

    This exception has more context than the default one in `jsonschema`.
    """


class HookError(SchemathesisError):
    """Happens during hooks loading."""

    module_path: str

    __slots__ = ("module_path",)

    def __init__(self, module_path: str) -> None:
        self.module_path = module_path

    def __str__(self) -> str:
        return f"Failed to load Schemathesis extensions from `{self.module_path}`"


class HookExecutionError(SchemathesisError):
    """Raised when a user-defined hook raises an exception during execution."""

    hook_name: str
    original_error: Exception | SystemExit
    # The extension whose method raised, if any
    extension: str | None

    __slots__ = ("hook_name", "original_error", "extension")

    def __init__(self, hook_name: str, original_error: Exception | SystemExit, *, extension: str | None = None) -> None:
        self.hook_name = hook_name
        self.original_error = original_error
        self.extension = extension

    def __str__(self) -> str:
        owner = f" of `{self.extension}` extension" if self.extension is not None else ""
        return f"Error in `{self.hook_name}` hook{owner}: {type(self.original_error).__name__}: {self.original_error}"


class UnexpectedExit(SchemathesisError):
    """Raised when user code or the application under test calls `sys.exit()`."""

    original_error: SystemExit

    __slots__ = ("original_error",)

    def __init__(self, original_error: SystemExit) -> None:
        self.original_error = original_error

    def __str__(self) -> str:
        return format_exception(self.original_error)


class InvalidRegexType(InvalidSchema):
    """Raised when an invalid type is used where a regex pattern is expected."""


class InvalidStateMachine(SchemathesisError):
    """Collection of validation errors found in API state machine transitions.

    Raised during schema initialization when one or more transitions
    contain invalid definitions, such as references to non-existent parameters
    or operations.
    """

    errors: list[InvalidTransition]

    __slots__ = ("errors",)

    def __init__(self, errors: list[InvalidTransition]) -> None:
        self.errors = errors

    def __str__(self) -> str:
        """Format state machine validation errors in a clear, hierarchical structure."""
        result = "The following API operations contain invalid link definitions:"

        # Group transitions by source operation, then by target and status
        by_source: dict[str, dict[tuple[str, str], list[InvalidTransition]]] = {}
        for transition in self.errors:
            source_group = by_source.setdefault(transition.source, {})
            target_key = (transition.target, transition.status_code)
            source_group.setdefault(target_key, []).append(transition)

        for source, target_groups in by_source.items():
            for (target, status), transitions in target_groups.items():
                for transition in transitions:
                    result += f"\n\n  {format_transition(source, status, transition.name, target)}\n"
                    for error in transition.errors:
                        result += f"\n     - {error.message}"
        return result


def format_transition(source: str, status: str, transition: str, target: str) -> str:
    return f"{source} -> [{status}] {transition} -> {target}"


class InvalidTransition(SchemathesisError):
    """Raised when a stateful transition contains one or more errors."""

    name: str
    source: str
    target: str
    status_code: str
    errors: list[TransitionValidationError]

    __slots__ = ("name", "source", "target", "status_code", "errors")

    def __init__(
        self,
        name: str,
        source: str,
        target: str,
        status_code: str,
        errors: list[TransitionValidationError],
    ) -> None:
        self.name = name
        self.source = source
        self.target = target
        self.status_code = status_code
        self.errors = errors


class TransitionValidationError(SchemathesisError):
    """Single validation error found during stateful transition validation."""

    message: str

    __slots__ = ("message",)

    def __init__(self, message: str) -> None:
        self.message = message


class MalformedMediaType(ValueError):
    """Raised on parsing of incorrect media type."""


class TooDeeplyNested(ValueError):
    """Raised on JSON with more nesting levels than Python can parse."""


class RejectedSchemaDefinition(InvalidSchema):
    """Raised when a definition does not hold up as a JSON Schema under its own draft."""


class UnsupportedSchema(InvalidSchema):
    """Raised when a definition is valid but describes values no generator here can produce."""

    @classmethod
    def from_reason(cls, reason: str) -> UnsupportedSchema:
        return cls(f"Failed to generate test cases for this API operation. Schemathesis does not support {reason}")


class InvalidRegexPattern(InvalidSchema):
    """Raised when a string pattern is not a valid regular expression."""

    @classmethod
    def from_jsonschema_rs_error(cls, error: ValidationError) -> InvalidRegexPattern:
        return cls(
            "Failed to generate test cases for this API operation because of "
            f"unsupported regular expression `{error.instance}`"
        )


class UnsupportedRegexPattern(InvalidRegexPattern):
    """Raised when a valid pattern contains constructs no value can be drawn from."""

    @classmethod
    def from_pattern(cls, pattern: str) -> UnsupportedRegexPattern:
        return cls(
            f"Failed to generate test cases for this API operation because of unsupported regular expression `{pattern}`"
        )


def is_regex_validation_error(exc: BaseException) -> TypeGuard[ValidationError]:
    """Check if exception is a jsonschema_rs.ValidationError for invalid regex."""
    return isinstance(exc, ValidationError) and exc.kind.name == "format" and exc.kind.value == "regex"


class InvalidHeadersExample(InvalidSchema):
    @classmethod
    def from_headers(cls, headers: dict[str, str]) -> InvalidHeadersExample:
        message = (
            "Failed to generate test cases from examples for this API operation because of "
            "some header examples are invalid:\n"
        )
        for key, value in headers.items():
            message += f"\n  - {key!r}={value!r}"
        message += "\n\nEnsure the header examples comply with RFC 7230, Section 3.2"
        return cls(message)


class IncorrectUsage(SchemathesisError):
    """Indicates incorrect usage of Schemathesis' public API."""


class UnsupportedType(SchemathesisError):
    """A schema type Schemathesis has no data generation strategy for."""

    # Each specification names the type in its own terms: headline, one-line summary, and how to add support.
    title: str
    summary: str
    suggestion: str
    name: str


class AuthenticationError(SchemathesisError):
    """Error during authentication provider execution.

    This error wraps exceptions that occur when obtaining or setting
    authentication data via custom auth providers.
    """

    def __init__(
        self,
        provider_name: str,
        method: str,
        message: str,
        *,
        include_common_causes: bool = True,
        show_traceback: bool = False,
        include_provider_context: bool = False,
    ) -> None:
        self.provider_name = provider_name
        self.method = method
        self.message = message
        self.show_traceback = show_traceback
        text = f"Error in '{provider_name}.{method}()': {message}" if include_provider_context else message
        if include_common_causes:
            text += (
                "\n\nCommon causes:\n"
                "  - Auth endpoint returned an error response\n"
                "  - Response format doesn't match expectations (text vs JSON)\n"
                "  - Network or connection issues\n"
                "  - Logic error in the authentication provider implementation"
            )
        super().__init__(text)


class DictionaryLoadingError(SchemathesisError):
    """A `from-operation` dictionary could not be filled from its source operation."""


class ApplicationShutdownError(SchemathesisError):
    """An in-process application failed while it was shutting down."""


class NoLinksFound(IncorrectUsage):
    """Raised when no valid links are available for stateful testing."""

    suggestion: str | None

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(message)
        self.suggestion = suggestion


class NoProducers(IncorrectUsage):
    """Raised when GraphQL stateful testing has no producer mutations to seed bundles.

    A producer is a mutation whose return type is an Object with an `id` field —
    e.g. `Mutation.addBook(...): Book!`. Without at least one, every consumer
    rule's bundle stays empty and no scenario can make progress.
    """


class InvalidRateLimit(IncorrectUsage):
    """Incorrect input for rate limiting."""

    def __init__(self, value: str) -> None:
        super().__init__(
            f"Invalid rate limit value: `{value}`. Should be in form `limit/interval`. "
            "Example: `10/m` for 10 requests per minute."
        )


class InternalError(SchemathesisError):
    """Internal error in Schemathesis."""


class SerializationError(SchemathesisError):
    """Can't serialize request payload."""


NAMESPACE_DEFINITION_URL = "https://github.com/OAI/OpenAPI-Specification/blob/master/versions/3.0.3.md#xmlNamespace"
UNBOUND_PREFIX_MESSAGE_TEMPLATE = (
    "Unbound prefix: `{prefix}`. "
    "You need to define this namespace in your API schema via the `xml.namespace` keyword. "
    f"See more at {NAMESPACE_DEFINITION_URL}"
)


class UnboundPrefix(SerializationError):
    """XML serialization error.

    It happens when the schema does not define a namespace that is used by some of its parts.
    """

    def __init__(self, prefix: str):
        super().__init__(UNBOUND_PREFIX_MESSAGE_TEMPLATE.format(prefix=prefix))


class RefResolutionError(SchemathesisError):
    """A reference the resolver could not follow."""


def unresolvable_reference(error: RefResolutionError) -> str:
    """The reference the resolver could not follow, as written in the schema."""
    notes = getattr(error, "__notes__", None)
    return str(notes[0]) if notes else str(error)


class UnresolvableReference(SchemathesisError):
    """A reference cannot be resolved."""

    def __init__(self, reference: str, reason: str | None = None) -> None:
        self.reference = reference
        self.reason = reason

    def __str__(self) -> str:
        message = f"Reference `{self.reference}` cannot be resolved"
        return f"{message}\n\n{self.reason}" if self.reason is not None else message


def _normalize_cycle_item(item: str) -> str:
    _, fragment = urldefrag(item)
    if fragment:
        return f"#{fragment}"
    return item


def _trim_cycle_to_first_repeat(items: list[str]) -> list[str]:
    start = items[0]
    result: list[str] = []
    for idx, item in enumerate(items):
        if idx > 0 and item == start:
            break
        result.append(item)
    return result


class InfiniteRecursiveReference(SchemathesisError):
    """A schema has required references forming an infinite cycle."""

    def __init__(self, reference: str, cycle: list[str]) -> None:
        self.reference = reference
        self.cycle = cycle

    def __str__(self) -> str:
        cycle = _trim_cycle_to_first_repeat([_normalize_cycle_item(item) for item in self.cycle])
        if len(cycle) == 1:
            return f"Schema `{self.reference}` has a required reference to itself"
        cycle_str = " ->\n  ".join(cycle + [cycle[0]])
        return f"Schema `{self.reference}` has required references forming a cycle:\n\n  {cycle_str}"


class SerializationNotPossible(SerializationError):
    """Not possible to serialize data to specified media type(s).

    This error occurs in two scenarios:
    1. When attempting to serialize to a specific media type that isn't supported
    2. When none of the available media types can be used for serialization
    """

    def __init__(self, message: str, media_types: list[str]) -> None:
        self.message = message
        self.media_types = media_types

    def __str__(self) -> str:
        return self.message

    @classmethod
    def from_media_types(cls, *media_types: str) -> SerializationNotPossible:
        """Create error when no available media type can be used."""
        return cls(SERIALIZATION_NOT_POSSIBLE_MESSAGE.format(", ".join(media_types)), media_types=list(media_types))

    @classmethod
    def for_media_type(cls, media_type: str) -> SerializationNotPossible:
        """Create error when a specific required media type isn't supported."""
        return cls(SERIALIZATION_FOR_TYPE_IS_NOT_POSSIBLE_MESSAGE.format(media_type), media_types=[media_type])


def not_found_message(item: str, noun: str, candidates: Iterable[str]) -> str:
    """Report a missing `item`, suggesting the closest of `candidates` if one is close enough."""
    message = f"`{item}` {noun} not found" if noun else f"`{item}` not found"
    closest = find_closest_match(item, candidates)
    if closest is not None:
        message += f". Did you mean `{closest}`?"
    return message


class OperationNotFound(LookupError, SchemathesisError):
    """Raised when an API operation cannot be found in the schema.

    This error typically occurs during schema access in user code when trying to
    reference a non-existent operation.
    """

    def __init__(self, message: str, item: str) -> None:
        self.message = message
        self.item = item

    def __str__(self) -> str:
        return self.message


@enum.unique
class LoaderErrorKind(enum.StrEnum):
    # Connection related issues
    CONNECTION_SSL = "connection_ssl"
    CONNECTION_OTHER = "connection_other"
    NETWORK_OTHER = "network_other"
    INVALID_CERTIFICATE = "invalid_certificate"

    # HTTP error codes
    HTTP_SERVER_ERROR = "http_server_error"
    HTTP_CLIENT_ERROR = "http_client_error"
    HTTP_NOT_FOUND = "http_not_found"
    HTTP_FORBIDDEN = "http_forbidden"

    # File access issues
    UNREADABLE_FILE = "unreadable_file"

    # Content decoding issues
    SYNTAX_ERROR = "syntax_error"
    UNEXPECTED_CONTENT_TYPE = "unexpected_content_type"
    YAML_NUMERIC_STATUS_CODES = "yaml_numeric_status_codes"
    YAML_NON_STRING_KEYS = "yaml_non_string_keys"

    # Open API validation
    OPEN_API_INVALID_SCHEMA = "open_api_invalid_schema"
    OPEN_API_UNSPECIFIED_VERSION = "open_api_unspecified_version"
    OPEN_API_UNSUPPORTED_VERSION = "open_api_unsupported_version"

    # GraphQL validation
    GRAPHQL_INVALID_SCHEMA = "graphql_invalid_schema"

    # gRPC validation
    GRPC_INVALID_DESCRIPTOR_SET = "grpc_invalid_descriptor_set"
    GRPC_REFLECTION_UNAVAILABLE = "grpc_reflection_unavailable"

    # WSDL validation
    WSDL_INVALID_DOCUMENT = "wsdl_invalid_document"

    # Unclassified
    UNCLASSIFIED = "unclassified"


class LoaderError(SchemathesisError):
    """Failed to load an API schema."""

    def __init__(
        self,
        kind: LoaderErrorKind,
        message: str,
        url: str | None = None,
        extras: list[str] | None = None,
    ) -> None:
        self.kind = kind
        self.message = message
        self.url = url
        self.extras = extras or []

    def __str__(self) -> str:
        return self.message


def get_request_error_extras(exc: RequestException) -> list[str]:
    """Extract additional context from a request exception."""
    from requests.exceptions import ChunkedEncodingError, ConnectionError, SSLError
    from urllib3.exceptions import MaxRetryError

    if not isinstance(exc, (ConnectionError, ChunkedEncodingError)):
        return []
    inner = exc.args[0] if exc.args else None
    if not isinstance(inner, BaseException) or not inner.args:
        # User code may raise these errors with plain text or without arguments.
        text = str(exc)
        return [text] if text else []
    if isinstance(exc, SSLError):
        # A TLS failure while reading the response body has no retry error around it.
        reason = str(inner.reason if isinstance(inner, MaxRetryError) else inner)
        return [_remove_ssl_line_number(reason).strip()]
    if isinstance(exc, ConnectionError):
        if isinstance(inner, MaxRetryError) and inner.reason is not None:
            arg = inner.reason.args[0]
            if isinstance(arg, str):
                if ":" not in arg:
                    reason = arg
                else:
                    _, reason = arg.split(":", maxsplit=1)
            else:
                reason = f"Max retries exceeded with url: {inner.url}"
            return [reason.strip()]
        return [" ".join(map(_clean_inner_request_message, inner.args))]
    if len(inner.args) == 1:
        return [str(inner.args[0])]
    return [str(inner.args[1])]


def _remove_ssl_line_number(text: str) -> str:
    return re.sub(r"\(_ssl\.c:\d+\)", "", text)


def _clean_inner_request_message(message: object) -> str:
    if isinstance(message, str) and message.startswith("HTTPConnectionPool"):
        return re.sub(r"HTTPConnectionPool\(.+?\): ", "", message).rstrip(".")
    return str(message)


def read_timeout_error(url: str, timeout: float | int, request: PreparedRequest | None = None) -> ReadTimeout:
    """A response that did not arrive within the timeout, in the form `requests` reports a late one."""
    from requests.exceptions import ReadTimeout

    return ReadTimeout(TimeoutError(f"{url}: Read timed out. (read timeout={timeout})"), request=request)


def is_read_timeout(exc: RequestException) -> bool:
    """Whether the response did not arrive within the timeout, before or after its headers."""
    from requests.exceptions import ReadTimeout
    from urllib3.exceptions import ReadTimeoutError

    # A timeout while reading the body arrives as a connection error that wraps the read timeout.
    return isinstance(exc, ReadTimeout) or isinstance(exc.args[0] if exc.args else None, ReadTimeoutError)


def get_request_error_message(exc: RequestException) -> str:
    """Extract user-facing message from a request exception."""
    from requests.exceptions import ChunkedEncodingError, ConnectionError, ReadTimeout, SSLError

    if isinstance(exc, ReadTimeout):
        text = str(exc)
        duration = re.search(r"read timeout=([^)]+)\)$", text)
        if duration is None:
            return text or "Read timed out"
        return f"Read timed out after {duration.group(1)} seconds"
    if isinstance(exc, SSLError):
        return "SSL verification problem"
    if isinstance(exc, ConnectionError):
        return "Connection failed"
    if isinstance(exc, ChunkedEncodingError):
        return "Connection broken. The server declared chunked encoding but sent an invalid chunk"
    return str(exc)


def split_traceback(traceback: str) -> list[str]:
    return [entry for entry in traceback.splitlines() if entry]


def format_exception(
    error: BaseException,
    *,
    with_traceback: bool = False,
    skip_frames: int = 0,
) -> str:
    """Format exception with optional traceback."""
    if not with_traceback:
        lines = traceback.format_exception_only(type(error), error)
        return "".join(lines).strip()

    trace = error.__traceback__
    if skip_frames > 0:
        trace = extract_nth_traceback(trace, skip_frames)
    lines = traceback.format_exception(type(error), error, trace)
    return "".join(lines).strip()


# Frames from Schemathesis itself, the standard library and installed packages are not application code.
_FOREIGN_CODE = (
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    *(sysconfig.get_path(name) for name in ("stdlib", "purelib", "platlib")),
)


def format_app_exception(error: BaseException, *, roots: tuple[str, ...]) -> str:
    """Format an exception an application raised, with only the frames of the application's own code.

    Frames under `roots`, the application's package directories or module files, are its own even when installed.
    """
    frames = [frame for frame in traceback.extract_tb(error.__traceback__) if _is_app_frame(frame.filename, roots)]
    lines = traceback.format_list(frames) + traceback.format_exception_only(type(error), error)
    return "".join(lines).strip()


def _is_app_frame(filename: str, roots: tuple[str, ...]) -> bool:
    if any(filename == root or filename.startswith(root + os.sep) for root in roots):
        return True
    return not filename.startswith(_FOREIGN_CODE)


def extract_nth_traceback(trace: TracebackType | None, n: int) -> TracebackType | None:
    depth = 0
    while depth < n and trace is not None:
        trace = trace.tb_next
        depth += 1
    return trace
