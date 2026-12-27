"""Handling of recoverable errors in Schemathesis Engine.

This module provides utilities for analyzing, classifying, and formatting exceptions
that occur during test execution via Schemathesis Engine.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, TypeGuard
from urllib.parse import urlsplit

from schemathesis import errors
from schemathesis.config import ConfigError
from schemathesis.core.errors import (
    ApplicationShutdownError,
    AuthenticationError,
    DictionaryLoadingError,
    HookExecutionError,
    SerializationNotPossible,
    TooDeeplyNested,
    UnexpectedExit,
    UnresolvableReference,
    UnsupportedType,
    format_exception,
    get_request_error_extras,
    get_request_error_message,
    split_traceback,
)
from schemathesis.core.output import escape_surrogates
from schemathesis.core.output.sanitization import sanitize_url
from schemathesis.core.transport import SERVER_GONE_ATTRIBUTE

if TYPE_CHECKING:
    import hypothesis.errors
    import requests

    from schemathesis.config import SanitizationConfig
    from schemathesis.engine._rate_limit_retry import TransportError
    from schemathesis.engine.context import TransportKwargs
    from schemathesis.generation.case import Case

__all__ = ["EngineErrorInfo", "DeadlineExceeded", "UnexpectedError"]


class DeadlineExceeded(errors.SchemathesisError):
    """Test took too long to run."""

    @classmethod
    def from_exc(cls, exc: hypothesis.errors.DeadlineExceeded) -> DeadlineExceeded:
        runtime = exc.runtime.total_seconds() * 1000
        deadline = exc.deadline.total_seconds() * 1000
        return cls(
            f"Test running time is too slow! It took {runtime:.2f}ms, which exceeds the deadline of {deadline:.2f}ms.\n"
        )


class UnexpectedError(errors.SchemathesisError):
    """An unexpected error during the engine execution.

    Used primarily to not let Hypothesis consider the test as flaky or detect multiple failures as we handle it
    on our side.
    """


class EngineErrorInfo:
    """Extended information about errors that happen during engine execution.

    It serves as a caching wrapper around exceptions to avoid repeated computations.
    """

    def __init__(self, error: Exception, code_sample: str | None = None) -> None:
        self._error = error
        self._code_sample = code_sample

    def __str__(self) -> str:
        return self._error_repr

    @cached_property
    def _kind(self) -> RuntimeErrorKind:
        """Error kind."""
        return _classify(error=self._error)

    @property
    def title(self) -> str:
        """A general error description."""
        import requests

        if isinstance(self._error, UnhealthyAPIError):
            return "Unhealthy API"

        if isinstance(self._error, UnresponsiveOperationError):
            return "Unresponsive Operation"

        if isinstance(self._error, DictionaryLoadingError):
            return "Dictionary Loading Error"

        if isinstance(self._error, ApplicationShutdownError):
            return "Application Shutdown Error"

        if isinstance(self._error, requests.RequestException):
            return "Network Error"

        if isinstance(self._error, UnsupportedType):
            return self._error.title

        if self._kind in (
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_DATA_TOO_LARGE,
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_FILTER_TOO_MUCH,
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_TOO_SLOW,
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_LARGE_BASE_EXAMPLE,
        ):
            return "Failed Health Check"

        if self._kind in (
            RuntimeErrorKind.SCHEMA_INVALID_REGULAR_EXPRESSION,
            RuntimeErrorKind.SCHEMA_UNSUPPORTED_REGULAR_EXPRESSION,
            RuntimeErrorKind.SCHEMA_INVALID_UNRESOLVABLE_REFERENCE,
            RuntimeErrorKind.SCHEMA_GENERIC,
            RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE,
        ):
            return "Schema Error"

        return {
            RuntimeErrorKind.SCHEMA_NO_LINKS_FOUND: "Missing Open API links",
            RuntimeErrorKind.SCHEMA_INVALID_STATE_MACHINE: "Invalid OpenAPI Links Definition",
            RuntimeErrorKind.SERIALIZATION_UNBOUND_PREFIX: "XML serialization error",
            RuntimeErrorKind.SERIALIZATION_NOT_POSSIBLE: "Serialization not possible",
            RuntimeErrorKind.AUTHENTICATION_ERROR: "Authentication Error",
            RuntimeErrorKind.CONFIG_ERROR: "Configuration Error",
            RuntimeErrorKind.HOOK_EXECUTION_ERROR: "Hook Error",
            RuntimeErrorKind.SERVER_UNAVAILABLE: "Server Unavailable",
            RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE_FILTER_HOOK: "Hook Error",
        }.get(self._kind, "Runtime Error")

    @property
    def message(self) -> str:
        """Detailed error description."""
        import requests

        if isinstance(self._error, requests.RequestException):
            return get_request_error_message(self._error)

        if isinstance(self._error, UnsupportedType):
            return self._error.summary

        if self._kind in (
            RuntimeErrorKind.SCHEMA_INVALID_REGULAR_EXPRESSION,
            RuntimeErrorKind.SCHEMA_UNSUPPORTED_REGULAR_EXPRESSION,
            RuntimeErrorKind.SCHEMA_GENERIC,
        ):
            return self._error.message  # type: ignore[attr-defined]

        return str(self._error)

    @cached_property
    def extras(self) -> list[str]:
        """Additional context about the error."""
        import requests

        if isinstance(self._error, requests.RequestException):
            return get_request_error_extras(self._error)

        return []

    @cached_property
    def _error_repr(self) -> str:
        return format_exception(self._error, with_traceback=False)

    @property
    def has_useful_traceback(self) -> bool:
        if isinstance(self._error, AuthenticationError):
            return self._error.show_traceback
        if isinstance(self._error, (DictionaryLoadingError, ApplicationShutdownError, TooDeeplyNested)):
            return False
        return self._kind not in (
            RuntimeErrorKind.CONFIG_ERROR,
            RuntimeErrorKind.SCHEMA_INVALID_REGULAR_EXPRESSION,
            RuntimeErrorKind.SCHEMA_UNSUPPORTED_REGULAR_EXPRESSION,
            RuntimeErrorKind.SCHEMA_INVALID_STATE_MACHINE,
            RuntimeErrorKind.SCHEMA_INVALID_UNRESOLVABLE_REFERENCE,
            RuntimeErrorKind.SCHEMA_GENERIC,
            RuntimeErrorKind.SCHEMA_NO_LINKS_FOUND,
            RuntimeErrorKind.SERIALIZATION_NOT_POSSIBLE,
            RuntimeErrorKind.HYPOTHESIS_UNSUPPORTED_TYPE,
            RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE,
            RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE_FILTER_HOOK,
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_LARGE_BASE_EXAMPLE,
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_TOO_SLOW,
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_DATA_TOO_LARGE,
            RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_FILTER_TOO_MUCH,
            RuntimeErrorKind.NETWORK_OTHER,
            RuntimeErrorKind.SERVER_UNAVAILABLE,
        )

    @cached_property
    def traceback(self) -> str:
        # For AuthenticationError, show only the original exception's traceback
        if isinstance(self._error, AuthenticationError) and self._error.__cause__ is not None:
            return format_exception(self._error.__cause__, with_traceback=True)
        # For errors that wrap one from user code, show only the original exception's traceback
        if isinstance(self._error, (HookExecutionError, UnexpectedExit)):
            return format_exception(self._error.original_error, with_traceback=True)
        return format_exception(self._error, with_traceback=True)

    @property
    def details(self) -> list[str]:
        """Lines shown under the message: error extras, or the traceback when it helps."""
        if self.extras:
            return self.extras
        if self.has_useful_traceback:
            return split_traceback(self.traceback)
        return []

    @property
    def code_sample(self) -> str | None:
        return self._code_sample

    def suggestion(
        self,
        *,
        bold: Callable[[str], str] = str,
        base_url_is_set: bool = False,
        sanitization: SanitizationConfig | None = None,
    ) -> str | None:
        if isinstance(self._error, (UnsupportedType, errors.NoLinksFound)):
            return self._error.suggestion
        import requests

        if (
            isinstance(self._error, requests.ConnectionError)
            and is_connection_refused(self._error)
            and not getattr(self._error, SERVER_GONE_ATTRIBUTE, False)
        ):
            # Nothing listened at the address; resets and proxy errors come from a server that did respond.
            address = _refused_address(self._error, sanitization)
            target = "its base URL" if address is None else bold(f"`{address}`")
            if base_url_is_set:
                return f"Check that the API is running and reachable at {target}."
            return f"Check that the API is running and reachable at {target}; set the address with {bold('`--url`')}."
        if isinstance(self._error, ServerUnavailable):
            if self._error.culprit_listed:
                return None
            if not self._error.recordable:
                return CRASH_MAY_BE_OLDER
        return get_runtime_error_suggestion(self._kind, bold=bold)

    def format(
        self,
        *,
        bold: Callable[[str], str] = str,
        indent: str = "    ",
        base_url_is_set: bool = False,
        sanitization: SanitizationConfig | None = None,
        replay: str | None = None,
    ) -> str:
        """Format error message with optional styling and traceback."""
        message = [f"{self.title}\n"]

        # Main message
        body = self.message or str(self._error)
        message.append(body)

        details = self.details
        if details:
            message.append("")  # Empty line before extras
            message.extend(f"{indent}{extra}" for extra in details)

        if self._code_sample is not None:
            commands = "\n".join(f"    {line}" if line else line for line in self._code_sample.splitlines())
            message.append(f"\nReproduce with:\n\n{commands}")
            if replay is not None:
                message.append(f"\n    {replay}")

        suggestion = self.suggestion(bold=bold, base_url_is_set=base_url_is_set, sanitization=sanitization)
        if suggestion is not None:
            message.append(f"\nTip: {suggestion}")

        return escape_surrogates("\n".join(message))


def extract_health_check_error(error: hypothesis.errors.FailedHealthCheck) -> hypothesis.HealthCheck | None:
    from schemathesis.generation.hypothesis.reporting import HEALTH_CHECK_TITLES

    for key, title in HEALTH_CHECK_TITLES.items():
        if title in str(error):
            return key
    return None


CRASH_MAY_BE_OLDER = "If the server crashed, the request that caused it may be older than these."


def get_runtime_error_suggestion(error_type: RuntimeErrorKind, bold: Callable[[str], str] = str) -> str | None:
    """Get a user-friendly suggestion for handling the error."""
    from hypothesis import HealthCheck

    from schemathesis.generation.hypothesis.reporting import HEALTH_CHECK_ACTIONS

    def _format_health_check_suggestion(label: str) -> str:
        base = {
            "data_too_large": HEALTH_CHECK_ACTIONS[HealthCheck.data_too_large],
            "filter_too_much": HEALTH_CHECK_ACTIONS[HealthCheck.filter_too_much],
            "too_slow": HEALTH_CHECK_ACTIONS[HealthCheck.too_slow],
            "large_base_example": HEALTH_CHECK_ACTIONS[HealthCheck.large_base_example],
        }[label]
        return f"{base} or bypass this health check using {bold(f'`--suppress-health-check={label}`')}."

    return {
        RuntimeErrorKind.CONNECTION_SSL: f"Bypass SSL verification with {bold('`--tls-verify=false`')}.",
        RuntimeErrorKind.SERVER_UNAVAILABLE: f"{CRASH_MAY_BE_OLDER}\nRecord every request sent with {bold('`--report=har`')}.",
        RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE: "Review all parameters and request body schemas for conflicting constraints.",
        RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE_FILTER_HOOK: "Review your `filter_case` hook to ensure it accepts at least some generated cases.",
        RuntimeErrorKind.SCHEMA_INVALID_REGULAR_EXPRESSION: "Ensure your regex follows ECMA 262 (JavaScript) syntax.\n"
        "For guidance, visit: https://json-schema.org/understanding-json-schema/reference/regular_expressions",
        RuntimeErrorKind.SCHEMA_UNSUPPORTED_REGULAR_EXPRESSION: "The pattern is valid - values matching it are what "
        "cannot be built.\nNarrow it, or provide examples for this operation.",
        RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_DATA_TOO_LARGE: _format_health_check_suggestion("data_too_large"),
        RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_FILTER_TOO_MUCH: _format_health_check_suggestion("filter_too_much"),
        RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_TOO_SLOW: _format_health_check_suggestion("too_slow"),
        RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_LARGE_BASE_EXAMPLE: _format_health_check_suggestion(
            "large_base_example"
        ),
    }.get(error_type)


@enum.unique
class RuntimeErrorKind(enum.StrEnum):
    """Classification of runtime errors."""

    # Connection related issues
    CONNECTION_SSL = "connection_ssl"
    CONNECTION_OTHER = "connection_other"
    NETWORK_OTHER = "network_other"
    SERVER_UNAVAILABLE = "server_unavailable"

    # Authentication issues
    AUTHENTICATION_ERROR = "authentication_error"

    # Configuration issues
    CONFIG_ERROR = "config_error"

    # Hypothesis issues
    HYPOTHESIS_UNSATISFIABLE = "hypothesis_unsatisfiable"
    HYPOTHESIS_UNSATISFIABLE_FILTER_HOOK = "hypothesis_unsatisfiable_filter_hook"
    HYPOTHESIS_UNSUPPORTED_TYPE = "hypothesis_unsupported_type"
    HYPOTHESIS_HEALTH_CHECK_DATA_TOO_LARGE = "hypothesis_health_check_data_too_large"
    HYPOTHESIS_HEALTH_CHECK_FILTER_TOO_MUCH = "hypothesis_health_check_filter_too_much"
    HYPOTHESIS_HEALTH_CHECK_TOO_SLOW = "hypothesis_health_check_too_slow"
    HYPOTHESIS_HEALTH_CHECK_LARGE_BASE_EXAMPLE = "hypothesis_health_check_large_base_example"

    SCHEMA_INVALID_REGULAR_EXPRESSION = "schema_invalid_regular_expression"
    SCHEMA_UNSUPPORTED_REGULAR_EXPRESSION = "schema_unsupported_regular_expression"
    SCHEMA_INVALID_STATE_MACHINE = "schema_invalid_state_machine"
    SCHEMA_INVALID_UNRESOLVABLE_REFERENCE = "schema_invalid_unresolvable_reference"
    SCHEMA_NO_LINKS_FOUND = "schema_no_links_found"
    SCHEMA_GENERIC = "schema_generic"

    HOOK_EXECUTION_ERROR = "hook_execution_error"

    SERIALIZATION_NOT_POSSIBLE = "serialization_not_possible"
    SERIALIZATION_UNBOUND_PREFIX = "serialization_unbound_prefix"

    UNCLASSIFIED = "unclassified"


def _classify(*, error: Exception) -> RuntimeErrorKind:
    """Classify an error."""
    import hypothesis.errors
    import requests
    from hypothesis import HealthCheck

    if isinstance(error, ServerUnavailable):
        return RuntimeErrorKind.SERVER_UNAVAILABLE

    if isinstance(error, UnsupportedType):
        return RuntimeErrorKind.HYPOTHESIS_UNSUPPORTED_TYPE

    # Configuration errors
    if isinstance(error, ConfigError):
        return RuntimeErrorKind.CONFIG_ERROR

    # Authentication errors
    if isinstance(error, AuthenticationError):
        return RuntimeErrorKind.AUTHENTICATION_ERROR

    # Network-related errors
    if isinstance(error, requests.RequestException):
        if isinstance(error, requests.exceptions.SSLError):
            return RuntimeErrorKind.CONNECTION_SSL
        if isinstance(error, requests.exceptions.ConnectionError):
            return RuntimeErrorKind.CONNECTION_OTHER
        return RuntimeErrorKind.NETWORK_OTHER

    # Hypothesis errors
    if (
        isinstance(error, hypothesis.errors.InvalidArgument)
        and str(error).endswith("larger than Hypothesis is designed to handle")
        or "because min_size is larger than Hypothesis supports" in str(error)
    ):
        return RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_LARGE_BASE_EXAMPLE
    if isinstance(error, hypothesis.errors.Unsatisfiable):
        if "filter_case" in str(error):
            return RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE_FILTER_HOOK
        return RuntimeErrorKind.HYPOTHESIS_UNSATISFIABLE
    if isinstance(error, hypothesis.errors.FailedHealthCheck):
        health_check = extract_health_check_error(error)
        if health_check is not None:
            return {
                HealthCheck.data_too_large: RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_DATA_TOO_LARGE,
                HealthCheck.filter_too_much: RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_FILTER_TOO_MUCH,
                HealthCheck.too_slow: RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_TOO_SLOW,
                HealthCheck.large_base_example: RuntimeErrorKind.HYPOTHESIS_HEALTH_CHECK_LARGE_BASE_EXAMPLE,
            }[health_check]
        return RuntimeErrorKind.UNCLASSIFIED
    # Hook errors
    if isinstance(error, errors.HookExecutionError):
        return RuntimeErrorKind.HOOK_EXECUTION_ERROR

    # Schema errors
    if isinstance(error, errors.InvalidSchema):
        if isinstance(error, errors.UnsupportedRegexPattern):
            return RuntimeErrorKind.SCHEMA_UNSUPPORTED_REGULAR_EXPRESSION
        if isinstance(error, errors.InvalidRegexPattern):
            return RuntimeErrorKind.SCHEMA_INVALID_REGULAR_EXPRESSION
        return RuntimeErrorKind.SCHEMA_GENERIC
    if isinstance(error, errors.InvalidStateMachine):
        return RuntimeErrorKind.SCHEMA_INVALID_STATE_MACHINE
    if isinstance(error, errors.NoLinksFound):
        return RuntimeErrorKind.SCHEMA_NO_LINKS_FOUND
    if isinstance(error, UnresolvableReference):
        return RuntimeErrorKind.SCHEMA_INVALID_UNRESOLVABLE_REFERENCE
    if isinstance(error, errors.SerializationError):
        if isinstance(error, errors.UnboundPrefix):
            return RuntimeErrorKind.SERIALIZATION_UNBOUND_PREFIX
        return RuntimeErrorKind.SERIALIZATION_NOT_POSSIBLE
    return RuntimeErrorKind.UNCLASSIFIED


def deduplicate_errors(errors: Sequence[Exception]) -> Iterator[Exception]:
    """Deduplicate a list of errors."""
    seen = set()
    serialization_media_types = set()

    for error in errors:
        # Collect media types
        if isinstance(error, SerializationNotPossible):
            serialization_media_types.update(error.media_types)
            continue

        message = canonicalize_error_message(error)
        if message not in seen:
            seen.add(message)
            yield error

    if serialization_media_types:
        yield SerializationNotPossible.from_media_types(*sorted(serialization_media_types))


MEMORY_ADDRESS_RE = re.compile("0x[0-9a-fA-F]+")
URL_IN_ERROR_MESSAGE_RE = re.compile(r"Max retries exceeded with url: .*? \(Caused by")


def canonicalize_error_message(error: Exception) -> str:
    """Canonicalize error messages by removing dynamic components."""
    message = format_exception(error, with_traceback=True)
    # Replace memory addresses
    message = MEMORY_ADDRESS_RE.sub("0xbaaaaaaaaaad", message)
    # Remove URL information
    return URL_IN_ERROR_MESSAGE_RE.sub("", message)


def drop_unhelpful_hypothesis_notes(exc: BaseException) -> None:
    notes = getattr(exc, "__notes__", [])
    if not notes:
        return
    # Keep the failing-example block as it shows operation sequences. Drop replay suggestions, which do
    # not work for Schemathesis, and "while generating" messages, which are internal Hypothesis details.
    # Hypothesis has worded the replay suggestion as "this example", "this test case" and "this failure".
    filtered_notes = [
        note for note in notes if not ("while generating" in note or note.strip().startswith("You can reproduce this "))
    ]
    if filtered_notes != notes:
        exc.__notes__ = filtered_notes


def is_inconsistent_replay(exc: BaseException) -> TypeGuard[AssertionError | IndexError]:
    # Hypothesis asserts rather than raising `Flaky` when a replay draws past a value an earlier run rejected.
    # Its shrinker indexes past the spans of a cached case drawn before a suggested value changed the strategy.
    if not isinstance(exc, (AssertionError, IndexError)):
        return False
    traceback = exc.__traceback__
    while traceback is not None and traceback.tb_next is not None:
        traceback = traceback.tb_next
    module = traceback.tb_frame.f_globals["__name__"] if traceback is not None else ""
    if isinstance(exc, AssertionError):
        return module == "hypothesis.internal.conjecture.datatree"
    return module.startswith("hypothesis.internal.conjecture.")


def is_unrecoverable_network_error(exc: Exception) -> bool:
    from http.client import RemoteDisconnected

    import requests
    from urllib3.exceptions import ProtocolError

    def has_connection_reset(inner: BaseException) -> bool:
        if isinstance(inner, (ConnectionAbortedError, ConnectionResetError)):
            return True
        exc_str = str(inner)
        if any(
            pattern in exc_str
            for pattern in [
                "Connection aborted",
                "Connection reset by peer",
                "[Errno 104]",
                "ECONNRESET",
                "An established connection was aborted",
            ]
        ):
            return True

        # An explicitly chained error is the real cause; otherwise the error raised while handling another one.
        parent = inner.__cause__ or inner.__context__
        if parent is not None:
            return has_connection_reset(parent)

        return False

    if isinstance(exc, (requests.Timeout, requests.exceptions.ChunkedEncodingError)):
        return True
    if (
        isinstance(exc.__context__, ProtocolError)
        and len(exc.__context__.args) == 2
        and isinstance(exc.__context__.args[1], RemoteDisconnected)
    ):
        return True

    return has_connection_reset(exc)


def is_dropped_connection(exc: Exception) -> bool:
    """Whether the server accepted the connection, but closed it before sending a complete response."""
    import requests

    return not isinstance(exc, requests.Timeout) and is_unrecoverable_network_error(exc)


def replayable_case_id(error: TransportError, case: Case, *, has_suspect: bool) -> str | None:
    """ID of the case if `st replay` can send its request again, alone or after the one that may have crashed the server."""
    return case.id if error.request is not None and (has_suspect or is_dropped_connection(error)) else None


class UnhealthyAPIError(Exception):
    """The API is unhealthy enough that the stateful phase cannot continue."""


class UnresponsiveOperationError(Exception):
    """Most requests to one operation time out while the rest of the API responds."""


def build_code_sample(
    case: Case, request: requests.PreparedRequest | requests.Request | None, transport_kwargs: TransportKwargs
) -> str:
    """Curl command for a sent request; errors raised while reading the body have no request."""
    if request is not None:
        headers = dict(request.headers)
    else:
        headers = {**dict(case.headers or {}), **transport_kwargs.get("headers", {})}
    return case.as_reproduction_command(headers=headers, verify=bool(transport_kwargs.get("verify", True)))


class ServerUnavailable(Exception):
    """The server stopped responding in the middle of the run."""

    # Whether a HAR report can record the requests sent to this server.
    recordable: bool
    # Whether the message lists a request the crash dropped, so the cause is very likely among them.
    culprit_listed: bool

    def __init__(self, message: str, *, recordable: bool, culprit_listed: bool) -> None:
        super().__init__(message)
        self.recordable = recordable
        self.culprit_listed = culprit_listed


def _refused_address(exc: requests.ConnectionError, sanitization: SanitizationConfig | None) -> str | None:
    request = exc.request
    if request is None or not request.url:
        return None
    return server_address(str(request.url), sanitization)


def server_address(url: str, sanitization: SanitizationConfig | None) -> str:
    """Scheme and authority of `url`, with credentials masked when `sanitization` is enabled."""
    parts = urlsplit(url)
    address = f"{parts.scheme}://{parts.netloc}"
    if sanitization is None or not sanitization.enabled:
        return address
    return sanitize_url(address, config=sanitization)


def is_connection_refused(exc: requests.ConnectionError) -> bool:
    """Whether the server refused the connection itself, not a proxy in front of it."""
    import requests

    if isinstance(exc, requests.exceptions.ProxyError):
        return False
    pending: list[object] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        if isinstance(current, ConnectionRefusedError):
            return True
        seen.add(id(current))
        # urllib3 keeps the socket error as the `reason` of its retry error, which requests wraps in `args`.
        pending.extend((current.__cause__, current.__context__, getattr(current, "reason", None), *current.args))
    return False


def never_reached_server(exc: BaseException | None) -> bool:
    """Whether the request failed before any server saw it: the connection timed out or was refused."""
    import requests

    return isinstance(exc, requests.ConnectTimeout) or (
        isinstance(exc, requests.ConnectionError) and is_connection_refused(exc)
    )


@dataclass(slots=True)
class UnrecoverableNetworkError:
    error: TransportError
    code_sample: str
    reason: str | None
    # The case that `st replay` can send again; `None` when no crash file is recorded for the error.
    case_id: str | None

    def __init__(
        self,
        error: TransportError,
        code_sample: str,
        *,
        case: Case,
        has_suspect: bool,
        reason: str | None = None,
    ) -> None:
        self.error = error
        self.code_sample = code_sample
        self.reason = reason
        self.case_id = replayable_case_id(error, case, has_suspect=has_suspect)


@dataclass(slots=True)
class TestingState:
    # Dict keyed by exception id to handle hypothesis reporting any of the encountered errors
    _unrecoverable_network_errors: dict[int, UnrecoverableNetworkError]

    __test__ = False  # opt out of pytest's class-collection heuristic

    def __init__(self) -> None:
        self._unrecoverable_network_errors = {}

    def store_unrecoverable_network_error(self, error: UnrecoverableNetworkError) -> None:
        """Store an unrecoverable network error keyed by exception identity."""
        self._unrecoverable_network_errors[id(error.error)] = error

    def get_code_sample_for(self, exc: BaseException) -> str | None:
        """Get the code sample for a matching exception, if any."""
        error = self._unrecoverable_network_errors.get(id(exc))
        return error.code_sample if error is not None else None

    def get_case_id_for(self, exc: BaseException) -> str | None:
        """ID of the recorded case whose connection was dropped with a matching exception, if any."""
        error = self._unrecoverable_network_errors.get(id(exc))
        return error.case_id if error is not None else None

    def take_unrecoverable_network_error(self) -> UnrecoverableNetworkError | None:
        """Return the stored unrecoverable network error and forget it, so it is reported once."""
        error = self.unrecoverable_network_error
        self._unrecoverable_network_errors.clear()
        return error

    @property
    def unrecoverable_network_error(self) -> UnrecoverableNetworkError | None:
        """Return any stored unrecoverable network error."""
        if self._unrecoverable_network_errors:
            return next(iter(self._unrecoverable_network_errors.values()))
        return None
