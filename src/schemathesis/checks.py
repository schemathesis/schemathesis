from __future__ import annotations

import enum
import inspect
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, TypeVar, cast

from typing_extensions import TypeIs

from schemathesis.auths import without_credentials
from schemathesis.config import ChecksConfig, ConfigError
from schemathesis.core import NOT_SET, NotSet
from schemathesis.core.errors import IncorrectUsage, UnexpectedExit
from schemathesis.core.failures import (
    AcceptServerError,
    ContentTypeServerError,
    CustomFailure,
    Failure,
    FailureGroup,
    ResponseTimeExceeded,
)
from schemathesis.core.registries import Registry
from schemathesis.core.time_budget import BudgetExpired
from schemathesis.core.transport import CallOutcome, Response, StatusClass, has_header
from schemathesis.engine import Status
from schemathesis.generation.meta import MEDIA_TYPE_PROBES, REQUEST_SHAPE_PROBES, CoverageScenario, coverage_scenario
from schemathesis.generation.overrides import Override
from schemathesis.hooks import HookContext, dispatch_after_validate, schema_hook_dispatchers, should_keep_failure

if TYPE_CHECKING:
    from requests.models import CaseInsensitiveDict

    from schemathesis.config import ProjectConfig
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.engine.run import PhaseName
    from schemathesis.generation.case import Case
    from schemathesis.schemas import BaseSchema

CheckFunction = Callable[["CheckContext", "Response", "Case"], bool | None]


@dataclass(slots=True)
class CheckResult:
    """Outcome of a single validation check."""

    name: str
    status: Status
    failure: Failure | None


class ResponseCheck(Protocol):
    """A class-based check that validates each response."""

    def after_response(self, ctx: CheckContext, response: Response, case: Case) -> bool | None: ...  # pragma: no cover


class RunCheck(Protocol):
    """A class-based check that validates the whole run, once all phases complete."""

    def after_run(self, ctx: CheckContext) -> None: ...  # pragma: no cover


# A registered check class implements `after_response`, `after_run`, or both.
CheckClass = type[ResponseCheck] | type[RunCheck]
CheckInstance = ResponseCheck | RunCheck
CheckT = TypeVar("CheckT", bound=CheckFunction | CheckClass)


class ResponseCheckEntry(NamedTuple):
    name: str
    instance: ResponseCheck
    lock: threading.Lock


ResponseChecks = list[ResponseCheckEntry]


@dataclass(slots=True)
class SentRequest:
    """A request a check sent with `CheckContext.send`, and its response."""

    case: Case
    response: Response
    label: str | None


class Inconclusive(enum.Enum):
    """Why a check without a failure does not show that an earlier failure of this check is gone."""

    # The schema has nothing to compare the response with.
    NOT_DOCUMENTED = "not_documented"
    # The API can respond like this whether or not the failure is gone, e.g. with a 401 sent before validating the data.
    RESPONSE = "response"
    # The request is not one that triggers such failures, so it shows nothing about the requests that do.
    REQUEST = "request"
    # The check compares answers to several requests, and some of them do not show how the API handles the data.
    COMPARISON = "comparison"


@dataclass(slots=True)
class CheckInternals:
    """Request inputs, scenario history and enabled checks for built-in checks; not a stable API for custom checks."""

    override: Override | None
    auth: tuple[str, str] | None
    headers: CaseInsensitiveDict | None
    transport_kwargs: dict[str, Any] | None
    recorder: ScenarioRecorder | None
    checks: list[CheckFunction]
    # Requests the running check sent with `CheckContext.send`, oldest first.
    sent: list[SentRequest] = field(default_factory=list)
    # Set by the running check, `None` if its answer is conclusive.
    inconclusive: Inconclusive | None = None

    @contextmanager
    def check_scope(self) -> Iterator[list[SentRequest]]:
        """Collect the requests one check call sends, and whether its answer is conclusive."""
        self.sent = []
        self.inconclusive = None
        try:
            yield self.sent
        finally:
            self.sent = []

    @property
    def has_concurrent_scenarios(self) -> bool:
        return self.recorder is not None and self.recorder.has_concurrent_scenarios

    def find_parent(self, *, case_id: str) -> Case | None:
        if self.recorder is not None:
            return self.recorder.find_parent(case_id=case_id)
        return None

    def find_related(self, *, case_id: str) -> Iterator[Case]:
        if self.recorder is not None:
            yield from self.recorder.find_related(case_id=case_id)

    def find_earlier_cases(self, *, case_id: str) -> Iterator[Case]:
        if self.recorder is not None:
            yield from self.recorder.find_earlier_cases(case_id=case_id)

    def find_response(self, *, case_id: str) -> Response | None:
        if self.recorder is not None:
            return self.recorder.find_response(case_id=case_id)
        return None

    def record_case(self, *, parent_id: str, case: Case) -> None:
        if self.recorder is not None:
            self.recorder.record_case(parent_id=parent_id, case=case, is_probe=True)

    @contextmanager
    def recorded(self, parent: Case, case: Case) -> Iterator[None]:
        """Record a request a check is about to send; one the time limit cuts off leaves no trace."""
        self.record_case(parent_id=parent.id, case=case)
        try:
            yield
        except BudgetExpired:
            if self.recorder is not None:
                self.recorder.forget_case(case_id=case.id)
            raise

    def record_response(self, *, case_id: str, response: Response) -> None:
        if self.recorder is not None:
            self.recorder.record_response(case_id=case_id, response=response)

    def send_copy(self, parent: Case, copy: Case, kwargs: dict[str, Any]) -> Response:
        """Send `copy` as a child of `parent` the way the run sends its test cases."""
        with self.recorded(parent, copy):
            response = copy.call(**kwargs)
        self.record_response(case_id=copy.id, response=response)
        return response

    def send_probe(self, parent: Case, probe: Case, kwargs: dict[str, Any]) -> Response:
        """Send `probe` as a child of `parent` with the given transport settings."""
        if parent.operation.app is not None:
            kwargs.setdefault("app", parent.operation.app)
        headers = kwargs.get("headers")
        if headers:
            in_effect = probe._without_hook_headers(headers)
            # A header of the parent that the probe leaves out was replaced by the check, not removed by a hook.
            kwargs["headers"] = {
                name: value
                for name, value in headers.items()
                if name in in_effect or (has_header(parent.headers, name) and not has_header(probe.headers, name))
            }
        with self.recorded(parent, probe):
            probe.settle_metadata()
            response = parent.operation.schema.transport.send(probe, **kwargs)
        self.record_response(case_id=probe.id, response=response)
        return response


class CheckContext:
    """Runtime context passed to validation check functions during API testing.

    Holds the configuration for the checked endpoint.
    """

    config: ChecksConfig
    """Configuration settings for validation checks."""
    # Undocumented on purpose: built-in checks only, may change without notice.
    internals: CheckInternals
    phase: PhaseName | None
    """The testing phase this context belongs to, or `None` for standalone validation."""
    auth_enforced_operations: set[str] | None
    """Operations already shown to reject missing and invalid credentials, shared across a run."""

    __slots__ = (
        "config",
        "internals",
        "phase",
        "auth_enforced_operations",
    )

    def __init__(
        self,
        override: Override | None,
        auth: tuple[str, str] | None,
        headers: CaseInsensitiveDict | None,
        config: ChecksConfig,
        transport_kwargs: dict[str, Any] | None,
        recorder: ScenarioRecorder | None = None,
        *,
        response_checks: ResponseChecks | None = None,
        phase: PhaseName | None = None,
        auth_enforced_operations: set[str] | None = None,
        optional_checks: frozenset[str] = frozenset(),
    ) -> None:
        self.config = config
        checks: list[CheckFunction] = []
        for check in CHECKS.get_all():
            if is_check_class(check):
                continue
            if config.is_enabled(check.__name__, optional=optional_checks):
                checks.append(check)
        if config.max_response_time.enabled:
            checks.append(max_response_time)
        if response_checks is not None:
            checks.extend(build_response_checks(response_checks))
        self.internals = CheckInternals(
            override=override,
            auth=auth,
            headers=headers,
            transport_kwargs=transport_kwargs,
            recorder=recorder,
            checks=checks,
        )
        self.phase = phase
        self.auth_enforced_operations = auth_enforced_operations

    def send(
        self,
        case: Case,
        *,
        base_url: str | None = None,
        headers: Mapping[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        path_parameters: dict[str, Any] | None = None,
        body: Any = NOT_SET,
        auth: None | NotSet = NOT_SET,
        label: str | None = None,
    ) -> Response:
        """Send a copy of `case` with the run's settings and credentials, and return its response.

        The copy appears in reports next to `case`. A failure the check raises afterwards reports the copy, with
        `case` as the request before it.

        Args:
            case: The request to copy, usually the checked one.
            base_url: Send the copy to another server, e.g. a candidate version of the API.
            headers: Replace the copy's headers; they also win over headers set for the whole run.
            query: Replace the copy's query parameters.
            cookies: Replace the copy's cookies.
            path_parameters: Replace the copy's path parameters.
            body: Replace the copy's body.
            auth: Pass `None` to send the copy without the run's credentials, e.g. to check that the API rejects it.
            label: Name for the copy in failure output, e.g. `candidate`.

        """
        from requests.structures import CaseInsensitiveDict

        anonymous = auth is None
        schema = case.operation.schema
        source = without_credentials(case) if anonymous else case
        copy = source.derive(
            headers=CaseInsensitiveDict(headers) if headers is not None else None,
            query=query,
            cookies=cookies,
            keep_auth=not anonymous,
        )
        if path_parameters is not None:
            copy.path_parameters = path_parameters
        if not isinstance(body, NotSet):
            copy.body = body
        if anonymous:
            kwargs = schema.transport_kwargs_without_credentials(case.operation, self.internals.transport_kwargs)
        else:
            kwargs = dict(self.internals.transport_kwargs or {})
        run_headers = kwargs.get("headers")
        if headers and run_headers:
            replaced = {name.lower() for name in headers}
            kwargs["headers"] = {name: value for name, value in run_headers.items() if name.lower() not in replaced}
        if base_url is not None:
            kwargs["base_url"] = base_url
        if anonymous:
            # Hooks may set credentials, so the copy skips them and goes straight to the transport.
            response = self.internals.send_probe(case, copy, kwargs)
        else:
            response = self.internals.send_copy(case, copy, kwargs)
        self.internals.sent.append(SentRequest(case=copy, response=response, label=label))
        return response


CheckMethodName = Literal["after_response", "after_run"]


def is_check_class(obj: object) -> TypeIs[CheckClass]:
    return isinstance(obj, type)


def implements_method(obj: object, name: CheckMethodName) -> bool:
    """Whether a check class or instance defines the given check method.

    Check classes are a user-defined plugin surface, so attribute probing is intentional.
    """
    return callable(getattr(obj, name, None))


# Recognized class-based check methods, each mapped to the Protocol that defines its signature.
CHECK_METHODS: dict[str, type] = {
    "after_response": ResponseCheck,
    "after_run": RunCheck,
}


def _method_parameters(name: CheckMethodName) -> list[str]:
    """Parameter names (excluding `self`) the given check method must accept, per its Protocol."""
    protocol = CHECK_METHODS[name]
    return list(inspect.signature(getattr(protocol, name)).parameters)[1:]


def _available_methods() -> str:
    return ", ".join(f"`{name}`" for name in CHECK_METHODS)


def _validate_check_class(cls: CheckClass) -> None:
    recognized = []
    for name, member in inspect.getmembers(cls, predicate=callable):
        if not name.startswith("after_"):
            continue
        if name not in CHECK_METHODS:
            raise IncorrectUsage(
                f"`{cls.__name__}` defines an unknown check method `{name}`. "
                f"Available check methods are: {_available_methods()}."
            )
        expected = _method_parameters(cast(CheckMethodName, name))
        # `member` is the unbound function from the class, so its signature includes `self`.
        parameters = list(inspect.signature(member).parameters.values())[1:]
        has_var_args = any(
            parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            for parameter in parameters
        )
        if not has_var_args and len(parameters) != len(expected):
            names = ", ".join(expected)
            raise IncorrectUsage(
                f"`{cls.__name__}.{name}` must accept {len(expected)} arguments ({names}) but takes {len(parameters)}."
            )
        recognized.append(name)
    if not recognized:
        raise IncorrectUsage(
            f"`{cls.__name__}` does not implement any check method. Define at least one of: {_available_methods()}."
        )


def build_response_checks(response_checks: ResponseChecks) -> list[CheckFunction]:
    result: list[CheckFunction] = []
    for name, instance, lock in response_checks:
        method = instance.after_response

        def run(
            ctx: CheckContext,
            response: Response,
            case: Case,
            _method: CheckFunction = method,
            _lock: threading.Lock = lock,
        ) -> bool | None:
            # Per-instance lock so distinct checks don't serialize on one global lock.
            with _lock:
                return _method(ctx, response, case)

        run.__name__ = name
        result.append(run)
    return result


def as_check_function(check: CheckFunction | ResponseCheck) -> CheckFunction:
    """A check passed to the Python API, with class-based check instances named after their class."""
    if implements_method(check, "after_response"):
        instance = cast(ResponseCheck, check)
        return build_response_checks([ResponseCheckEntry(type(instance).__name__, instance, threading.Lock())])[0]
    return cast(CheckFunction, check)


CHECKS = Registry[CheckFunction | CheckClass]()


def _instantiate_check(cls: CheckClass, config_kwargs: dict[str, Any]) -> CheckInstance:
    if not config_kwargs:
        return cls()
    signature = inspect.signature(cls)
    params = signature.parameters
    has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_keyword:
        return cls(**config_kwargs)
    known = set(params)
    unknown = set(config_kwargs) - known
    if unknown:
        if known:
            key_word = "key" if len(known) == 1 else "keys"
            hint = f"Valid {key_word}: {', '.join(sorted(known))}."
        else:
            hint = f"{cls.__name__!r} defines no configurable __init__ parameters."
        raise ConfigError(f"Check {cls.__name__!r} does not accept config key(s): {', '.join(sorted(unknown))}. {hint}")
    return cls(**config_kwargs)


@dataclass(slots=True)
class ClassBasedChecks:
    """Class-based check instances, built once per run and shared across all worker threads."""

    instances: dict[str, CheckInstance]
    # Per-instance locks so distinct checks don't serialize globally.
    locks: dict[str, threading.Lock]
    # Operations whose missing and invalid credentials were already rejected in this run.
    auth_enforced_operations: set[str] = field(default_factory=set)

    @classmethod
    def from_registry(cls, config: ChecksConfig) -> ClassBasedChecks:
        # A configured section for an unknown name is a typo; CLI-selected checks have no settings.
        registered = set(CHECKS.get_all_names())
        unknown = sorted(name for name in config.custom_kwargs if name not in registered)
        if unknown:
            raise ConfigError(
                f"Unknown check(s) in configuration: {', '.join(unknown)}. "
                "Each configured `[checks.<name>]` must match a built-in check or a registered custom check."
            )
        instances: dict[str, CheckInstance] = {}
        for item in CHECKS.get_all():
            if not is_check_class(item):
                continue
            name = item.__name__
            if not config.get_by_name(name=name).enabled:
                continue
            kwargs = config.custom_kwargs.get(name, {})
            try:
                instances[name] = _instantiate_check(item, kwargs)
            except ConfigError:
                raise
            except Exception as exc:
                raise ConfigError(f"Failed to initialize check {name!r}: {exc}") from exc
        return cls(instances=instances, locks={name: threading.Lock() for name in instances})

    def for_responses(self, *, skip: Collection[str] = ()) -> ResponseChecks:
        """Response checks, except the named ones, which the caller replaces with its own instances."""
        return [
            ResponseCheckEntry(name, cast(ResponseCheck, instance), self.locks[name])
            for name, instance in self.instances.items()
            if name not in skip and implements_method(instance, "after_response")
        ]

    def for_run(self) -> list[tuple[str, RunCheck]]:
        return [
            (name, cast(RunCheck, instance))
            for name, instance in self.instances.items()
            if implements_method(instance, "after_run")
        ]


_CLASS_BASED_CHECKS_LOCK = threading.Lock()


def class_based_checks_for(schema: BaseSchema) -> ClassBasedChecks:
    # Cached per schema outside the engine and built once under a lock, so `after_response` and `after_run` share it.
    cached = schema._class_based_checks
    if cached is None:
        with _CLASS_BASED_CHECKS_LOCK:
            cached = schema._class_based_checks
            if cached is None:
                cached = ClassBasedChecks.from_registry(config=schema.config.checks_config_for())
                schema._class_based_checks = cached
    return cached


def load_all_checks() -> None:
    # Importing registers all Open API checks
    from schemathesis.specs.openapi.checks import status_code_conformance  # noqa: F401


def check(func: CheckT) -> CheckT:
    """Register a custom validation check.

    Args:
        func: A function `(ctx, response, case)` validating a single response, or a class with
            `after_response` and/or `after_run` methods for checks that span the whole run.

    Example:
        ```python
        import schemathesis

        @schemathesis.check
        def check_cors_headers(ctx, response, case):
            \"\"\"Verify CORS headers are present\"\"\"
            if "Access-Control-Allow-Origin" not in response.headers:
                raise AssertionError("Missing CORS headers")
        ```

    A class-based check may implement `after_response` (per response) and `after_run` (once after all phases).
    Shrinking and replay may call `after_response` again, so keep accumulated data idempotent (sets or min/max,
    not counters):

        ```python
        @schemathesis.check
        class EnsureReachability:
            \"\"\"Fail if any tested operation never returned a 2xx response during the run.\"\"\"

            def __init__(self):
                self.reached = set()
                self.tested = set()

            def after_response(self, ctx, response, case):
                label = case.operation.label
                self.tested.add(label)
                if 200 <= response.status_code < 300:
                    self.reached.add(label)

            def after_run(self, ctx):
                unreachable = self.tested - self.reached
                if unreachable:
                    raise AssertionError("never returned 2xx: " + ", ".join(sorted(unreachable)))
        ```

    Schemathesis passes matching config file values to the keyword arguments of the class's `__init__`:

        ```toml
        [checks.EnsureReachability]
        ignore_operations = ["POST /health"]
        ```

    """
    name = func.__name__
    if name in CHECKS.get_all_names():
        existing = CHECKS.get_one(name)
        # Same-module re-register (re-exec/reload) is fine; a different module is shadowing.
        if existing is not func and existing.__module__ != func.__module__:
            raise IncorrectUsage(f"A check named {name!r} is already registered.")
    if is_check_class(func):
        _validate_check_class(func)
    CHECKS.register(func)
    return func


def _check_media_type_probe(
    ctx: CheckContext, case: Case, scenario: CoverageScenario, status_code: int, expected_statuses: list[str]
) -> None:
    """Report a server error only when the probe's `Content-Type` or `Accept` causes it."""
    header = (
        "Accept"
        if scenario in (CoverageScenario.MALFORMED_ACCEPT, CoverageScenario.UNSATISFIABLE_ACCEPT)
        else "Content-Type"
    )
    headers = case.headers.copy()
    headers.pop(header, None)
    # Same request without the probed header; if it fails too, ordinary requests report the error instead.
    control = case.derive(headers=headers, keep_auth=True)
    control_response = ctx.internals.send_probe(case, control, dict(ctx.internals.transport_kwargs or {}))
    if not case.operation.schema.is_response_status_expected(control_response, expected_statuses):
        return
    value = case.headers[header]
    if scenario == CoverageScenario.MALFORMED_ACCEPT:
        raise AcceptServerError(
            operation=case.operation.label,
            status_code=status_code,
            message=(
                f"Malformed `Accept: {value}` returned {status_code}, "
                "expected a non-5xx response such as 406 Not Acceptable\n\n"
                "Ignore an unparsable `Accept` or reject it with 400 or 406"
            ),
        )
    if scenario == CoverageScenario.UNSATISFIABLE_ACCEPT:
        raise AcceptServerError(
            operation=case.operation.label,
            status_code=status_code,
            message=(
                f"`Accept: {value}` returned {status_code}, expected 406 Not Acceptable\n\n"
                "Respond with 406 to `Accept` values the operation cannot satisfy, or ignore them"
            ),
        )
    if scenario == CoverageScenario.MALFORMED_CONTENT_TYPE:
        if value == "multipart/form-data":
            problem = f"`Content-Type: multipart/form-data` without a boundary returned {status_code}"
        else:
            problem = f"Malformed `Content-Type: {value}` returned {status_code}"
        message = (
            f"{problem}, expected 400 Bad Request or 415 Unsupported Media Type\n\n"
            "Reject a malformed `Content-Type` before parsing the request body"
        )
    else:
        message = (
            f"Undeclared `Content-Type: {value}` returned {status_code}, "
            "expected 415 Unsupported Media Type\n\n"
            "Reject media types the operation does not accept with 415"
        )
    raise ContentTypeServerError(operation=case.operation.label, status_code=status_code, message=message)


@check
def not_a_server_error(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    """Verify that the response is not a server-side error."""
    expected_statuses = ctx.config.not_a_server_error.expected_statuses or []

    status_code = response.status_code
    scenario = coverage_scenario(case)
    if scenario in REQUEST_SHAPE_PROBES:
        # Refused methods and media types hide how the operation handles the data.
        ctx.internals.inconclusive = Inconclusive.REQUEST
    mark_unhandled_data(ctx, response, case)
    if not case.operation.schema.is_response_status_expected(response, expected_statuses):
        if scenario in MEDIA_TYPE_PROBES:
            _check_media_type_probe(ctx, case, scenario, status_code, expected_statuses)
            return None
        # A server that does not serve the operation at all has not failed on the data it was sent.
        if case.operation.schema.classify_call_outcome(case, response) is CallOutcome.NOT_SERVED:
            return None
        raise case.operation.schema.server_error(case, response)
    case.operation.schema.evaluate_server_error(ctx, response, case)
    return None


def mark_unhandled_data(
    ctx: CheckContext, response: Response, case: Case, *, include_server_errors: bool = False
) -> None:
    """Refused credentials, rate limits and server errors hide how the operation handles the data."""
    schema = case.operation.schema
    status = schema.classify_status(schema.response_status_code(response))
    if (
        status.is_auth_failure
        or status is StatusClass.RATE_LIMITED
        or (include_server_errors and status.is_server_error)
    ):
        ctx.internals.inconclusive = Inconclusive.RESPONSE


DEFAULT_MAX_RESPONSE_TIME = 10.0


def max_response_time(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    limit = ctx.config.max_response_time.limit or DEFAULT_MAX_RESPONSE_TIME
    elapsed = response.elapsed
    if elapsed > limit:
        raise ResponseTimeExceeded(
            operation=case.operation.label,
            message=f"Actual: {elapsed * 1000:.2f}ms\nLimit: {limit * 1000:.2f}ms",
            elapsed=elapsed,
            deadline=limit,
        )
    return None


def _failures_from_exception(
    name: str,
    operation_label: str | None,
    exc: BaseException,
    *,
    checked_case_id: str | None = None,
    sent: list[SentRequest] | None = None,
) -> Iterator[Failure]:
    if isinstance(exc, Failure):
        yield _link_sent(exc.with_traceback(None), checked_case_id, sent)
    elif isinstance(exc, FailureGroup):
        for failure in exc.exceptions:
            yield _link_sent(failure, checked_case_id, sent)
    elif isinstance(exc, AssertionError):
        yield CustomFailure(
            operation=operation_label,
            title=f"Custom check failed: `{name}`",
            message=str(exc),
            exception=exc,
            case_id=sent[-1].case.id if sent else None,
            checked_case_id=checked_case_id if sent else None,
            sent_case_ids=tuple(request.case.id for request in sent or ()),
            sent_labels={request.case.id: request.label for request in sent or () if request.label is not None},
        )


def _link_sent(failure: Failure, checked_case_id: str | None, sent: list[SentRequest] | None) -> Failure:
    """Point a failure raised for a request the check sent at the requests before it."""
    sent_case_ids = tuple(request.case.id for request in sent or ())
    if failure.case_id in sent_case_ids:
        failure.checked_case_id = checked_case_id
        failure.sent_case_ids = sent_case_ids[: sent_case_ids.index(failure.case_id) + 1]
        failure.sent_labels = {request.case.id: request.label for request in sent or () if request.label is not None}
    return failure


def run_checks(
    *,
    case: Case,
    response: Response,
    ctx: CheckContext,
    checks: Iterable[CheckFunction],
    on_failure: Callable[[str, set[Failure], Failure], None],
    on_success: Callable[[str, Case], None] | None = None,
    on_skip: Callable[[str, Case], None] | None = None,
) -> set[Failure]:
    """Run checks against a response; in callbacks, `ctx.internals` still describes the check they are about."""
    collected: set[Failure] = set()

    for check in checks:
        name = check.__name__
        with ctx.internals.check_scope() as sent:
            try:
                skip_check = check(ctx, response, case)
            except (Failure, AssertionError, FailureGroup) as exc:
                raised = exc
            except BudgetExpired:
                # Without all its responses the check has no verdict; what other checks find still counts.
                continue
            except (Exception, SystemExit) as exc:
                import requests

                recorder = ctx.internals.recorder
                if recorder is not None:
                    if isinstance(exc, requests.RequestException):
                        recorder.record_check_request_error(name=name, case=case, error=exc)
                    else:
                        recorder.record_check_error(name=name, case_id=case.id)
                if isinstance(exc, SystemExit):
                    # Left alone, it silently ends the thread that tests the operation.
                    raise UnexpectedExit(exc) from exc
                raise
            else:
                on_done = on_skip if skip_check else on_success
                if on_done is not None:
                    on_done(name, case)
                continue
            # Filtering outside the `except` block keeps the check's failure out of a hook error's traceback.
            kept = False
            for failure in _failures_from_exception(
                name, case.operation.label, raised, checked_case_id=case.id, sent=sent
            ):
                if not should_keep_failure(failure, case, response):
                    if ctx.internals.recorder is not None:
                        ctx.internals.recorder.record_filtered_failure(case_id=case.id)
                    continue
                kept = True
                on_failure(name, collected, failure)
            # Every failure was dropped, so the check ran and raised nothing the run cares about.
            if not kept and on_success:
                on_success(name, case)

    return collected


@dataclass(slots=True)
class _CheckOutcomes:
    """Outcomes kept for `after_validate` hooks, each one also passed on to the caller's callbacks."""

    on_failure: Callable[[str, set[Failure], Failure], None]
    on_success: Callable[[str, Case], None] | None
    results: list[CheckResult] = field(default_factory=list)

    def failed(self, name: str, collected: set[Failure], failure: Failure) -> None:
        self.results.append(CheckResult(name=name, status=Status.FAILURE, failure=failure))
        self.on_failure(name, collected, failure)

    def succeeded(self, name: str, case: Case) -> None:
        self.results.append(CheckResult(name=name, status=Status.SUCCESS, failure=None))
        if self.on_success is not None:
            self.on_success(name, case)


def validate(
    *,
    case: Case,
    response: Response,
    ctx: CheckContext,
    checks: Iterable[CheckFunction],
    on_failure: Callable[[str, set[Failure], Failure], None],
    on_success: Callable[[str, Case], None] | None = None,
) -> set[Failure]:
    """Run a set of checks against a response, then pass their outcomes to `after_validate` hooks."""
    dispatchers = schema_hook_dispatchers(case.operation.schema)
    if not any(dispatcher.defines("after_validate") for dispatcher in dispatchers):
        return run_checks(
            case=case, response=response, ctx=ctx, checks=checks, on_failure=on_failure, on_success=on_success
        )
    outcomes = _CheckOutcomes(on_failure=on_failure, on_success=on_success)
    collected = run_checks(
        case=case, response=response, ctx=ctx, checks=checks, on_failure=outcomes.failed, on_success=outcomes.succeeded
    )
    dispatch_after_validate(
        *dispatchers,
        context=HookContext(operation=case.operation),
        case=case,
        response=response,
        results=outcomes.results,
    )
    return collected


def collect_after_run_failures(
    config: ProjectConfig,
    class_based_checks: ClassBasedChecks,
    transport_kwargs: dict[str, Any] | None = None,
) -> list[Failure]:
    """Run each class-based check's `after_run` once the run has completed and collect their failures."""
    checks = class_based_checks.for_run()
    if not checks:
        return []
    from requests.structures import CaseInsensitiveDict

    headers = config.headers_for()
    ctx = CheckContext(
        override=None,
        auth=config.auth_for(),
        headers=CaseInsensitiveDict(headers) if headers else None,
        config=config.checks_config_for(),
        transport_kwargs=transport_kwargs,
        recorder=None,
        response_checks=None,
        phase=None,
    )
    failures: list[Failure] = []
    for name, instance in checks:
        try:
            instance.after_run(ctx)
        except (Failure, AssertionError, FailureGroup) as exc:
            failures.extend(_failures_from_exception(name, None, exc))
        except Exception as exc:
            # A check bug must not crash the run; report it.
            failures.append(
                CustomFailure(
                    operation=None,
                    title=f"Check `{name}` raised an unexpected error",
                    message=f"{type(exc).__name__}: {exc}",
                    exception=exc,
                )
            )
    return failures


def __getattr__(name: str) -> CheckFunction:
    # Import machinery probes dunders like `__path__` while this module is still initializing
    if not name.startswith("__"):
        load_all_checks()
    try:
        # Built-in checks are all functions
        return cast("CheckFunction", CHECKS.get_one(name))
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


def __dir__() -> list[str]:
    load_all_checks()
    return sorted(list(globals().keys()) + CHECKS.get_all_names())
