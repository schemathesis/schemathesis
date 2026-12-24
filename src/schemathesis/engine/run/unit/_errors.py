"""Translate deferred and iteration-time errors into `NonFatalError` events."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Protocol, TypeGuard

import hypothesis.errors
from jsonschema_rs import ValidationError

from schemathesis.core.errors import (
    AuthenticationError,
    InternalError,
    InvalidHeadersExample,
    InvalidRegexPattern,
    InvalidRegexType,
    InvalidSchema,
    RejectedSchemaDefinition,
    SchemaLocation,
    SerializationNotPossible,
    UnresolvableReference,
    is_regex_validation_error,
)
from schemathesis.core.failures import Failure, FailureGroup
from schemathesis.engine import Status, events
from schemathesis.engine.errors import (
    DeadlineExceeded,
    TestingState,
    UnexpectedError,
    clear_hypothesis_notes,
    is_inconsistent_replay,
)
from schemathesis.generation.hypothesis.reporting import (
    build_health_check_error,
    build_unsatisfiable_error,
    is_empty_strategy_error,
)

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation


class NonFatalErrorFactory(Protocol):
    def __call__(
        self, error: Exception, code_sample: str | None = None
    ) -> events.NonFatalError: ...  # pragma: no cover


def prefer_spec_error(exc: Exception, operation: APIOperation) -> Exception:
    """Prefer the specification's own error - it shows the offending object and where it sits in the document."""
    if not isinstance(exc, RejectedSchemaDefinition):
        return exc
    try:
        operation.schema.validate()
    except ValidationError as error:
        return _invalid_schema(error, operation)
    return exc


def _invalid_schema(error: ValidationError, operation: APIOperation) -> InvalidSchema:
    return InvalidSchema.from_jsonschema_error(
        error,
        path=operation.path,
        method=operation.method,
        config=operation.schema.config.output,
        location=SchemaLocation.maybe_from_error_path(error.instance_path, operation.schema.specification.version),
    )


def translate_iteration_exception(
    exc: Exception,
    *,
    operation: APIOperation,
    state: TestingState,
    non_fatal_error: NonFatalErrorFactory,
) -> events.NonFatalError:
    if isinstance(exc, hypothesis.errors.Unsatisfiable):
        return _unsatisfiable_error(operation, non_fatal_error)
    if isinstance(exc, hypothesis.errors.InvalidArgument):
        return non_fatal_error(exc)
    if isinstance(exc, ValidationError):
        return _from_validation_error(exc, state=state, non_fatal_error=non_fatal_error)
    if isinstance(
        exc,
        (InvalidSchema, SerializationNotPossible, UnresolvableReference, InvalidHeadersExample),
    ):
        return non_fatal_error(prefer_spec_error(exc, operation))
    if isinstance(exc, hypothesis.errors.DeadlineExceeded):
        return non_fatal_error(DeadlineExceeded.from_exc(exc))
    clear_hypothesis_notes(exc)
    pattern_error = _non_string_pattern_error(exc)
    if pattern_error is not None:
        return non_fatal_error(pattern_error)
    code_sample = state.get_code_sample_for(exc)
    return non_fatal_error(exc, code_sample=code_sample)


def classify_test_exception(
    exc: Exception | BaseExceptionGroup,
    *,
    operation: APIOperation,
    state: TestingState,
    errors: list[Exception],
    non_fatal_error: NonFatalErrorFactory,
) -> tuple[Status, list[events.NonFatalError]]:
    """Map an exception raised by a Hypothesis-driven test into a scenario status and events to report."""
    # Hypothesis groups the failures it found and shrank separately
    if isinstance(exc, Failure) or (
        isinstance(exc, BaseExceptionGroup) and exc.split((FailureGroup, Failure))[1] is None
    ):
        # A request that timed out or dropped before the failure was found is still this operation's finding.
        stored = state.take_unrecoverable_network_error()
        if stored is not None:
            return Status.FAILURE, [non_fatal_error(stored.error, code_sample=stored.code_sample)]
        return Status.FAILURE, []
    if isinstance(exc, UnexpectedError):
        # It could be an error in user-defined extensions, network errors or internal Schemathesis errors
        return Status.ERROR, []
    if isinstance(exc, hypothesis.errors.Flaky) or is_inconsistent_replay(exc):
        return _classify_flaky(exc, state=state, errors=errors, non_fatal_error=non_fatal_error)
    if isinstance(exc, BaseExceptionGroup):
        return Status.ERROR, list(
            _iter_group_errors(exc, operation=operation, state=state, non_fatal_error=non_fatal_error)
        )
    if isinstance(exc, hypothesis.errors.FailedHealthCheck):
        return Status.ERROR, [non_fatal_error(build_health_check_error(operation, exc, with_tip=False))]
    if isinstance(exc, hypothesis.errors.Unsatisfiable):
        return Status.ERROR, [_unsatisfiable_error(operation, non_fatal_error)]
    if isinstance(exc, AuthenticationError):
        return Status.ERROR, [non_fatal_error(exc)]
    if isinstance(exc, AssertionError):
        # Comes from `hypothesis`
        return Status.ERROR, [_from_assertion_error(exc, operation=operation, non_fatal_error=non_fatal_error)]
    if isinstance(exc, hypothesis.errors.InvalidArgument):
        return Status.ERROR, [_from_invalid_argument(exc, operation=operation, non_fatal_error=non_fatal_error)]
    if isinstance(exc, hypothesis.errors.DeadlineExceeded):
        return Status.ERROR, [non_fatal_error(DeadlineExceeded.from_exc(exc))]
    if isinstance(exc, ValidationError):
        return Status.ERROR, [_from_validation_error(exc, state=state, non_fatal_error=non_fatal_error)]
    clear_hypothesis_notes(exc)
    pattern_error = _non_string_pattern_error(exc)
    if pattern_error is not None:
        return Status.ERROR, [non_fatal_error(pattern_error)]
    return Status.ERROR, [
        non_fatal_error(prefer_spec_error(exc, operation), code_sample=state.get_code_sample_for(exc))
    ]


def _unsatisfiable_error(operation: APIOperation, non_fatal_error: NonFatalErrorFactory) -> events.NonFatalError:
    return non_fatal_error(
        build_unsatisfiable_error(operation, with_tip=False, filter_tracker=operation.filter_case_tracker)
    )


def _from_invalid_argument(
    exc: hypothesis.errors.InvalidArgument, *, operation: APIOperation, non_fatal_error: NonFatalErrorFactory
) -> events.NonFatalError:
    if is_empty_strategy_error(exc):
        return non_fatal_error(build_unsatisfiable_error(operation, with_tip=False))
    health_check = build_health_check_error(operation, exc, with_tip=False)
    if isinstance(health_check, hypothesis.errors.FailedHealthCheck):
        return non_fatal_error(health_check)
    return non_fatal_error(exc)


def _from_validation_error(
    exc: ValidationError, *, state: TestingState, non_fatal_error: NonFatalErrorFactory
) -> events.NonFatalError:
    if is_regex_validation_error(exc):
        return non_fatal_error(InvalidRegexPattern.from_jsonschema_rs_error(exc))
    return non_fatal_error(exc, code_sample=state.get_code_sample_for(exc))


def _non_string_pattern_error(exc: Exception) -> InvalidRegexType | None:
    # Likely a YAML parsing issue. E.g. `00:00:00.00` (without quotes) is parsed as float `0.0`
    if str(exc) != "first argument must be string or compiled pattern":
        return None
    return InvalidRegexType(
        "Invalid `pattern` value: expected a string. If your schema is in YAML, ensure `pattern` values are quoted",
    )


def _classify_flaky(
    exc: hypothesis.errors.Flaky | AssertionError | IndexError,
    *,
    state: TestingState,
    errors: list[Exception],
    non_fatal_error: NonFatalErrorFactory,
) -> tuple[Status, list[events.NonFatalError]]:
    if isinstance(exc.__cause__, hypothesis.errors.DeadlineExceeded):
        return Status.ERROR, [non_fatal_error(DeadlineExceeded.from_exc(exc.__cause__))]
    if isinstance(exc, hypothesis.errors.FlakyFailure):
        deadlines = [sub for sub in exc.exceptions if isinstance(sub, hypothesis.errors.DeadlineExceeded)]
        if deadlines:
            return Status.ERROR, [non_fatal_error(DeadlineExceeded.from_exc(sub)) for sub in deadlines]
    if errors:
        return Status.ERROR, []
    # Unrecoverable network errors, e.g. timeouts, skip `errors` and reach Hypothesis as raised;
    # report them here so a replay-induced `Flaky` does not read as a check failure.
    unrecoverable = state.unrecoverable_network_error
    if unrecoverable is not None:
        return Status.ERROR, [non_fatal_error(unrecoverable.error, code_sample=unrecoverable.code_sample)]
    # Hypothesis could not reproduce the result on replay. Check failures are recorded when they happen,
    # so an unreproducible result with no observed failure is generation noise.
    return Status.SUCCESS, []


def _iter_group_errors(
    exc: BaseExceptionGroup,
    *,
    operation: APIOperation,
    state: TestingState,
    non_fatal_error: NonFatalErrorFactory,
) -> Iterator[events.NonFatalError]:
    unexplained: list[Exception] = []
    reported = False
    seen_schema_errors: set[tuple[str, str, str]] = set()
    for sub_exc in _iter_causes(exc):
        if is_regex_validation_error(sub_exc):
            reported = True
            yield non_fatal_error(InvalidRegexPattern.from_jsonschema_rs_error(sub_exc))
        elif isinstance(sub_exc, InvalidSchema):
            reported = True
            identity = _schema_error_identity(sub_exc, operation)
            if identity not in seen_schema_errors:
                seen_schema_errors.add(identity)
                yield non_fatal_error(sub_exc)
        else:
            code_sample = state.get_code_sample_for(sub_exc)
            if code_sample is not None and isinstance(sub_exc, Exception):
                reported = True
                clear_hypothesis_notes(sub_exc)
                yield non_fatal_error(sub_exc, code_sample=code_sample)
            # Check failures and errors raised while testing a case are recorded when they happen
            elif _is_unrecorded_error(sub_exc):
                unexplained.append(sub_exc)
    # Other errors often restate a schema error reported above, so they are shown only when nothing else is
    if not reported:
        yield from (
            translate_iteration_exception(sub_exc, operation=operation, state=state, non_fatal_error=non_fatal_error)
            for sub_exc in unexplained
        )


def _iter_causes(exc: BaseExceptionGroup) -> Iterator[BaseException]:
    for sub_exc in exc.exceptions:
        # The message of an error that did not repeat includes internal state with unmasked request headers
        if isinstance(sub_exc, hypothesis.errors.FlakyFailure):
            yield from sub_exc.exceptions
        else:
            yield sub_exc


def _schema_error_identity(error: InvalidSchema, operation: APIOperation) -> tuple[str, str, str]:
    return (error.message, error.method or operation.method, error.path or operation.path)


def _is_unrecorded_error(exc: BaseException) -> TypeGuard[Exception]:
    return isinstance(exc, Exception) and not isinstance(exc, (Failure, FailureGroup, UnexpectedError))


def _from_assertion_error(
    exc: AssertionError, *, operation: APIOperation, non_fatal_error: NonFatalErrorFactory
) -> events.NonFatalError:
    try:
        operation.schema.validate()
        message = "Unexpected error during testing of this API operation"
        text = str(exc)
        if text:
            message += f": {text}"
        try:
            raise InternalError(message) from exc
        except InternalError as internal:
            return non_fatal_error(internal)
    except ValidationError as error:
        return non_fatal_error(_invalid_schema(error, operation))
