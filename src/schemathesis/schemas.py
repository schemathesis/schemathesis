from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable, Generator, Iterator, Mapping, MutableMapping, Set
from dataclasses import dataclass, field
from functools import cached_property, lru_cache, wraps
from inspect import iscoroutinefunction
from itertools import chain
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    NoReturn,
    TypeVar,
    cast,
)
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

from schemathesis import transport
from schemathesis.config import ConfigError, GenerationConfig, ProjectConfig, SanitizationConfig
from schemathesis.core import NOT_SET, SCHEMATHESIS_TEST_CASE_HEADER, Body, NotSet, curl, media_types
from schemathesis.core.adapter import OperationParameter, ResponsesContainer
from schemathesis.core.behaviors import BehaviorSources
from schemathesis.core.crashes import parse_crash
from schemathesis.core.errors import IncorrectUsage, InvalidSchema, format_app_exception
from schemathesis.core.failures import FailureGroup, ServerError
from schemathesis.core.jsonschema.types import JsonSchemaObject
from schemathesis.core.parameters import LOCATION_TO_CONTAINER, ParameterLocation, SkippedParameter
from schemathesis.core.result import Ok, Result
from schemathesis.core.runtime import RuntimeProbeState
from schemathesis.core.statistic import ApiStatistic, StatefulInference
from schemathesis.core.time_budget import TimeBudget
from schemathesis.core.transport import (
    HTTP_STATUS_CODES_BY_CLASS,
    MISSING_RESOURCE_STATUSES,
    CallOutcome,
    HttpMethod,
    LowercaseHttpMethod,
    Response,
    StatusClass,
    expand_status_code,
    expand_status_codes,
    http_status_class,
    is_uninformative_status,
)
from schemathesis.generation import GenerationMode, overrides
from schemathesis.generation.case import Case
from schemathesis.generation.coverage import GenerationSession
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.hypothesis.given import GivenInput, given_proxy
from schemathesis.generation.meta import CaseMetadata, TestPhase
from schemathesis.generation.suggestions import Suggestions
from schemathesis.hooks import HookDispatcherMark, dispatch_classify_call_outcome
from schemathesis.python.application import application_roots
from schemathesis.transport.prepare import body_with_credentials, prepare_path, prepare_request

from .auths import AuthStorage, ReauthState, compute_retry_on_statuses
from .filters import (
    FilterSet,
    FilterValue,
    MatcherFunc,
    RegexValue,
)
from .hooks import (
    HookDispatcher,
    HookScope,
    hook_decorator_for,
)

if TYPE_CHECKING:
    from typing import Self

    import httpx
    import httpx2
    import requests
    from hypothesis import HealthCheck
    from hypothesis.strategies import SearchStrategy
    from requests.structures import CaseInsensitiveDict
    from werkzeug.test import TestResponse

    from schemathesis.auths import AuthContext, AuthProvider
    from schemathesis.checks import CheckContext, ClassBasedChecks
    from schemathesis.core import Specification
    from schemathesis.core.cache import CacheWriter
    from schemathesis.core.error_feedback import ErrorFeedbackStore
    from schemathesis.core.error_feedback.store import Observation, ObservationKind
    from schemathesis.core.schema_analysis import SchemaWarning
    from schemathesis.core.spec import AuthFlow
    from schemathesis.engine.link_calibration import LinkCalibrationState
    from schemathesis.engine.observations import Observations
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.generation.hypothesis.reporting import FilterCaseTracker, UnhealthyParameter
    from schemathesis.generation.stateful.links import LinkedField
    from schemathesis.generation.stateful.state_machine import APIStateMachine, LinkCandidate, StepInput, StepOutput
    from schemathesis.python._constants.pool import ConstantsPool
    from schemathesis.resources import ExtraDataSource, PoolPick

_NO_SANITIZATION = SanitizationConfig(enabled=False)


@lru_cache
def get_full_path(base_path: str, path: str) -> str:
    # Double `%` so wire-form `base_path` survives `unquote`; `quote` stops `path` parsing as an absolute URL.
    return unquote(urljoin(base_path.replace("%", "%25"), quote(path.lstrip("/"))))


def wrap_test_function(func: Callable) -> Callable:
    """Wrap a test function so it gets its own hook dispatcher, keeping it sync or async like `func`."""
    if iscoroutinefunction(func):

        @wraps(func)
        async def test_wrapper(*args: Any, **kwargs: Any) -> Any:
            return await func(*args, **kwargs)

    else:

        @wraps(func)
        def test_wrapper(*args: Any, **kwargs: Any) -> Any:
            return func(*args, **kwargs)

    HookDispatcher.add_dispatcher(test_wrapper)
    return test_wrapper


# Checks validate every response against the same few status lists.
@lru_cache(maxsize=64)
def _invalid_status_values(statuses: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(status for status in statuses if not expand_status_code(status))


@dataclass(eq=False)
class BaseSchema(Mapping):
    raw_schema: JsonSchemaObject
    config: ProjectConfig
    location: str | None = None
    filter_set: FilterSet = field(default_factory=FilterSet)
    app: Any = None
    hooks: HookDispatcher = field(default_factory=lambda: HookDispatcher(scope=HookScope.SCHEMA))
    auth: AuthStorage = field(default_factory=AuthStorage)
    test_function: Callable | None = None
    suggestions: Suggestions = field(default_factory=Suggestions)
    behavior_sources: BehaviorSources = field(default_factory=BehaviorSources)
    # App identity + registry version the cached pool was built from.
    _constants_pool_cache: tuple[object, int, ConstantsPool] | None = field(
        init=False, default=None, repr=False, compare=False
    )
    # Check instances outside the engine; clones build their own, so `after_run` fires once per test function.
    _class_based_checks: ClassBasedChecks | None = field(init=False, default=None, repr=False, compare=False)
    # Whether an exception from an in-process app propagates to the caller; the engine reports it as a failure.
    raise_app_exceptions: bool = field(init=False, default=True, repr=False, compare=False)
    # Limits every request sent for the schema; the engine sets the one of its run.
    time_budget: TimeBudget = field(init=False, default_factory=TimeBudget, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.hook = hook_decorator_for(self.hooks)  # type: ignore[method-assign]
        # Engine probes update this state across the phases of one run; spec schemas may extend it.
        self._probe_state = RuntimeProbeState()

    @property
    @abstractmethod
    def specification(self) -> Specification:
        raise NotImplementedError

    @property
    def title(self) -> str | None:
        return None

    def get_transport(self, app: object) -> transport.BaseTransport:
        """Transport that sends this schema's cases to `app`, or over the network when `app` is `None`."""
        return transport.get(app)

    @property
    def transport(self) -> transport.BaseTransport:
        return self.get_transport(self.app)

    def as_reproduction_command(
        self, case: Case, *, headers: Mapping[str, Any] | None, verify: bool, base_url: str | None = None
    ) -> str:
        """Command that reproduces `case` outside Schemathesis."""
        return case.as_curl_command(headers, verify, base_url=base_url)

    def as_curl_command(
        self, case: Case, *, headers: Mapping[str, Any] | None, verify: bool, base_url: str | None = None
    ) -> str:
        """Generate a curl command that reproduces `case`."""
        request_data = prepare_request(case, headers, config=self.config.output.sanitization, base_url=base_url)
        result = curl.generate(
            method=str(request_data.method),
            url=str(request_data.url),
            body=request_data.body,
            verify=verify,
            headers=dict(request_data.headers),
            known_generated_headers=dict(case.headers or {}),
        )
        if result.warnings:
            warnings_text = "\n\n".join(f"⚠️  {warning}" for warning in result.warnings)
            return f"{result.command}\n\n{warnings_text}"
        return result.command

    def as_transport_kwargs(
        self, case: Case, *, base_url: str | None, headers: dict[str, str] | None
    ) -> dict[str, Any]:
        """Prepare `case` for the schema's transport."""
        kwargs = self.transport.serialize_case(case, base_url=base_url, headers=headers)
        return {**kwargs, **body_with_credentials(case, {})}

    def is_security_param_negated(self, case: Case) -> bool:
        return False

    def alternative_credentials(
        self, operation: APIOperation, *, include_required: bool = False
    ) -> list[tuple[ParameterLocation, str]]:
        # Generated credentials that only some of the accepted security requirements need, or all generated ones.
        return []

    def declared_credentials(self, operation: APIOperation) -> list[tuple[ParameterLocation, str]]:
        # Credentials that the operation's security requirements declare.
        return []

    def unused_credentials(
        self, operation: APIOperation, headers: Mapping[str, Any], cookies: Mapping[str, Any]
    ) -> list[tuple[ParameterLocation, str]]:
        # Alternative credentials that explicit `headers` and `cookies` make unnecessary.
        # Only reached for schemas that generate credentials, which override it.
        raise NotImplementedError

    def security_auth_providers(self) -> Iterator[AuthProvider]:
        # Auth providers bound to declared security schemes. Only OpenAPI has them.
        return iter(())

    def without_credentials(self, case: Case) -> Case:
        """Copy `case` without the credentials it carries."""
        headers = case.headers.copy()
        # Auth providers may set a plain dictionary, where the key keeps the casing they wrote.
        for key in list(headers):
            if key.lower() == "authorization":
                del headers[key]
        return case.derive(headers=headers)

    def transport_kwargs_without_credentials(
        self, operation: APIOperation, kwargs: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """Copy the run's transport settings without the credentials they carry."""
        stripped = dict(kwargs or {})
        stripped["headers"] = {
            key: value for key, value in (stripped.get("headers") or {}).items() if key.lower() != "authorization"
        }
        # A session can hold credentials in its auth or its headers.
        stripped.pop("session", None)
        stripped.pop("auth", None)
        return stripped

    @abstractmethod
    def apply_auth(self, case: Case, context: AuthContext) -> bool:
        """Apply spec-specific authentication to `case`; return whether any was applied."""
        raise NotImplementedError

    def auth_flow(self) -> AuthFlow | None:
        """Sign-up and login flow the schema declares, or `None` when there is none."""
        return None

    @property
    def credential_options(self) -> str:
        """Where users set credentials, for messages."""
        return "`--auth` or `-H`"

    @cached_property
    def reauth_retry_statuses(self) -> frozenset[int]:
        return compute_retry_on_statuses(self)

    @property
    def reauth_state(self) -> ReauthState:
        """Fresh per call, so a tripped breaker does not leak into later calls."""
        return ReauthState(retry_on_statuses=self.reauth_retry_statuses)

    def _repr_pretty_(self, *args: Any, **kwargs: Any) -> None: ...

    def include(
        self,
        func: MatcherFunc | None = None,
        *,
        name: FilterValue | None = None,
        name_regex: str | None = None,
        method: FilterValue | None = None,
        method_regex: str | None = None,
        path: FilterValue | None = None,
        path_regex: str | None = None,
        tag: FilterValue | None = None,
        tag_regex: RegexValue | None = None,
        operation_id: FilterValue | None = None,
        operation_id_regex: RegexValue | None = None,
    ) -> BaseSchema:
        """Return a new schema containing only operations matching the specified criteria.

        Args:
            func: Custom filter function that accepts operation context.
            name: Operation name(s) to include.
            name_regex: Regex pattern for operation names.
            method: HTTP method(s) to include.
            method_regex: Regex pattern for HTTP methods.
            path: API path(s) to include.
            path_regex: Regex pattern for API paths.
            tag: OpenAPI tag(s) to include.
            tag_regex: Regex pattern for OpenAPI tags.
            operation_id: Operation ID(s) to include.
            operation_id_regex: Regex pattern for operation IDs.

        Returns:
            New schema instance with applied include filters.

        """
        filter_set = self.filter_set.with_include(
            func,
            name=name,
            name_regex=name_regex,
            method=method,
            method_regex=method_regex,
            path=path,
            path_regex=path_regex,
            tag=tag,
            tag_regex=tag_regex,
            operation_id=operation_id,
            operation_id_regex=operation_id_regex,
        )
        return self.clone(filter_set=filter_set)

    def exclude(
        self,
        func: MatcherFunc | None = None,
        *,
        name: FilterValue | None = None,
        name_regex: str | None = None,
        method: FilterValue | None = None,
        method_regex: str | None = None,
        path: FilterValue | None = None,
        path_regex: str | None = None,
        tag: FilterValue | None = None,
        tag_regex: RegexValue | None = None,
        operation_id: FilterValue | None = None,
        operation_id_regex: RegexValue | None = None,
        deprecated: bool = False,
    ) -> BaseSchema:
        """Return a new schema excluding operations matching the specified criteria.

        Args:
            func: Custom filter function that accepts operation context.
            name: Operation name(s) to exclude.
            name_regex: Regex pattern for operation names.
            method: HTTP method(s) to exclude.
            method_regex: Regex pattern for HTTP methods.
            path: API path(s) to exclude.
            path_regex: Regex pattern for API paths.
            tag: OpenAPI tag(s) to exclude.
            tag_regex: Regex pattern for OpenAPI tags.
            operation_id: Operation ID(s) to exclude.
            operation_id_regex: Regex pattern for operation IDs.
            deprecated: Whether to exclude deprecated operations.

        Returns:
            New schema instance with applied exclude filters.

        """
        filter_set = self.filter_set.with_exclude(
            func,
            name=name,
            name_regex=name_regex,
            method=method,
            method_regex=method_regex,
            path=path,
            path_regex=path_regex,
            tag=tag,
            tag_regex=tag_regex,
            operation_id=operation_id,
            operation_id_regex=operation_id_regex,
            deprecated=deprecated,
        )
        return self.clone(filter_set=filter_set)

    @abstractmethod
    def __iter__(self) -> Iterator[str]:
        raise NotImplementedError

    def __getitem__(self, item: str) -> APIOperationMap:
        __tracebackhide__ = True
        try:
            return self._get_operation_map(item)
        except KeyError as exc:
            self.on_missing_operation(item, exc)

    @abstractmethod
    def _get_operation_map(self, key: str) -> APIOperationMap:
        raise NotImplementedError

    @abstractmethod
    def on_missing_operation(self, item: str, exc: KeyError) -> NoReturn:
        raise NotImplementedError

    def __len__(self) -> int:
        return self.statistic.operations.total

    def hook(self, hook: str | Callable) -> Callable:
        """Register a hook function for this schema only.

        Args:
            hook: Hook name string or hook function to register.

        """
        return self.hooks.hook(hook)

    def get_full_path(self, path: str) -> str:
        return get_full_path(self.base_path, path)

    def _should_skip(self, operation: APIOperation) -> bool:
        """Whether the schema's filters leave `operation` out."""
        return not self.filter_set.applies_to(operation)

    # Distinguishes operations that share one HTTP location in security reports.
    def get_location_param(self, operation: APIOperation) -> str:
        return ""

    @property
    def base_path(self) -> str:
        """Path of the configured `base_url`, else the schema's declared base path; always ends with `/`."""
        if self.config.base_url:
            path = urlsplit(self.config.base_url).path
        else:
            path = self.declared_base_path()
        if not path.endswith("/"):
            path += "/"
        return path

    @abstractmethod
    def declared_base_path(self) -> str:
        raise NotImplementedError

    def _build_base_url(self) -> str:
        path = self.declared_base_path()
        parts = urlsplit(self.location or "")[:2] + (path, "", "")
        return urlunsplit(parts)

    @cached_property
    def _cached_base_url(self) -> str:
        """Cached base URL computation since schema doesn't change."""
        return self._build_base_url()

    def get_base_url(self) -> str:
        base_url = self.config.base_url
        if base_url is not None:
            return base_url.rstrip("/")
        return self._cached_base_url

    @property
    def declared_base_url(self) -> str | None:
        """Absolute base URL the schema itself advertises, if any."""
        return None

    def validate(self) -> None:
        return None

    @cached_property
    def statistic(self) -> ApiStatistic:
        return self._measure_statistic()

    @abstractmethod
    def _measure_statistic(self) -> ApiStatistic:
        raise NotImplementedError

    @abstractmethod
    def get_all_operations(self) -> Generator[Result[APIOperation, InvalidSchema], None, None]:
        raise NotImplementedError

    def get_strategies_from_examples(
        self, operation: APIOperation, feedback: FeedbackSources = NO_FEEDBACK, **kwargs: Any
    ) -> list[SearchStrategy[Case]]:
        raise NotImplementedError

    def get_parameter_serializer(self, operation: APIOperation, location: str) -> Callable | None:
        # Specs without per-location serialization rules send values as generated.
        return None

    def parametrize(self) -> Callable:
        """Return a decorator that marks a test function for `pytest` parametrization.

        The decorated function runs with test cases generated from the schema's API operations. To reuse it with
        several schemas, assign the result of each call to a distinct name.

        Returns:
            Decorator function for test parametrization.

        Raises:
            IncorrectUsage: If applied on top of another `parametrize()` call on the same function.

        """

        def wrapper(func: Callable) -> Callable:
            from schemathesis.pytest.plugin import SchemaHandleMark

            if SchemaHandleMark.is_set(func):

                def wrapped_test(*_: Any, **__: Any) -> NoReturn:
                    raise IncorrectUsage(
                        f"You have applied `parametrize` to the `{func.__name__}` test more than once, which "
                        "overrides the previous decorator. "
                        "The `parametrize` decorator could be applied to the same function at most once."
                    )

                return wrapped_test

            test_wrapper = wrap_test_function(func)
            cloned = self.clone(test_function=test_wrapper)
            SchemaHandleMark.set(test_wrapper, cloned)
            return test_wrapper

        return wrapper

    def given(self, *args: GivenInput, **kwargs: GivenInput) -> Callable:
        """Proxy to Hypothesis's `given` decorator for adding custom strategies.

        Args:
            *args: Positional arguments passed to `hypothesis.given`.
            **kwargs: Keyword arguments passed to `hypothesis.given`.

        """
        return given_proxy(*args, **kwargs)

    def clone(self, *, test_function: Callable | NotSet = NOT_SET, filter_set: FilterSet | NotSet = NOT_SET) -> Self:
        if isinstance(test_function, NotSet):
            _test_function = self.test_function
        else:
            _test_function = test_function
        if isinstance(filter_set, NotSet):
            _filter_set = self.filter_set
        else:
            _filter_set = filter_set

        cloned = self.__class__(
            self.raw_schema,
            config=self.config,
            location=self.location,
            app=self.app,
            hooks=self.hooks,
            auth=self.auth,
            test_function=_test_function,
            filter_set=_filter_set,
            suggestions=self.suggestions,
            behavior_sources=self.behavior_sources,
        )
        # Extraction imports the app and walks its modules; a clone shares the app, so it shares the result.
        cloned._constants_pool_cache = self._constants_pool_cache
        cloned.raise_app_exceptions = self.raise_app_exceptions
        return cloned

    def get_local_hook_dispatcher(self) -> HookDispatcher | None:
        # No test function outside pytest, e.g. via `APIOperation.as_strategy()`
        if self.test_function is not None:
            # No dispatcher with `LazySchema`
            return HookDispatcherMark.get(self.test_function)
        return None

    def prepare_multipart(
        self,
        form_data: dict[str, Any],
        operation: APIOperation,
        media_type: str,
        selected_content_types: dict[str, str] | None = None,
    ) -> tuple[list | None, dict[str, Any] | None]:
        raise NotImplementedError

    def make_case(
        self,
        *,
        operation: APIOperation,
        method: HttpMethod | None = None,
        path: str | None = None,
        path_parameters: dict[str, Any] | None = None,
        headers: dict[str, Any] | CaseInsensitiveDict | None = None,
        cookies: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Body = NOT_SET,
        media_type: str | None = None,
        multipart_content_types: dict[str, str] | None = None,
        meta: CaseMetadata | None = None,
    ) -> Case:
        from requests.structures import CaseInsensitiveDict

        return Case(
            operation=operation,
            method=method or cast("HttpMethod", operation.method.upper()),
            path=path or operation.path,
            path_parameters=path_parameters or {},
            headers=CaseInsensitiveDict() if headers is None else CaseInsensitiveDict(headers),
            cookies=cookies or {},
            query=query or {},
            body=body,
            media_type=self._case_media_type(operation, body, media_type),
            multipart_content_types=multipart_content_types,
            meta=meta,
        )

    @abstractmethod
    def _case_media_type(self, operation: APIOperation, body: Body, media_type: str | None) -> str | None:
        """Media type of a new case when the caller gives `media_type`, possibly `None`."""
        raise NotImplementedError

    @abstractmethod
    def get_case_strategy(
        self,
        operation: APIOperation,
        hooks: HookDispatcher | None = None,
        auth_storage: AuthStorage | None = None,
        generation_mode: GenerationMode = GenerationMode.POSITIVE,
        feedback: FeedbackSources = NO_FEEDBACK,
        *,
        path_parameters: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = NOT_SET,
        media_type: str | None = None,
        phase: TestPhase = TestPhase.FUZZING,
    ) -> SearchStrategy[Case]:
        raise NotImplementedError

    def operations_with_incoming_links(self) -> set[str]:
        """Labels of operations that another operation links to; empty when the spec has no links."""
        return set()

    def resource_producers(self) -> dict[str, set[str]]:
        """For every operation that consumes a resource, the operations that appear to produce it.

        Absent means the operation consumes nothing, or the spec infers no resources; empty means nothing produces it.
        """
        return {}

    @abstractmethod
    def as_state_machine(self) -> type[APIStateMachine]:
        """Create a state machine class for stateful testing of linked API operations.

        Returns:
            APIStateMachine subclass configured for this schema.

        """
        raise NotImplementedError

    def build_state_machine(
        self,
        *,
        feedback: FeedbackSources,
        link_calibration: LinkCalibrationState | None,
    ) -> type[APIStateMachine]:
        """Engine-internal variant of `as_state_machine` that wires per-run state."""
        # Specs whose transitions use neither runtime feedback nor link calibration build the plain machine.
        return self.as_state_machine()

    @abstractmethod
    def get_tags(self, operation: APIOperation) -> list[str] | None:
        raise NotImplementedError

    def get_filter_tags(self, operation: APIOperation) -> list[str] | None:
        """Tags that tag filters match for this operation."""
        return self.get_tags(operation)

    def get_operation_id(self, operation: APIOperation) -> str | None:
        return None

    @abstractmethod
    def is_deprecated(self, operation: APIOperation) -> bool:
        raise NotImplementedError

    @abstractmethod
    def create_extra_data_source(self) -> ExtraDataSource | None:
        """Data source that augments generation with real data; `None` when the schema type has none."""
        raise NotImplementedError

    def validate_response(
        self,
        operation: APIOperation,
        response: Response,
        *,
        case: Case | None = None,
    ) -> bool:
        """Raise a failure if the response does not conform to the schema; `False` if the schema does not describe it."""
        raise NotImplementedError

    def is_served(self, case: Case, response: Response) -> bool:
        """Whether `response` comes from the operation of `case`, not from a server that has no such operation."""
        # Routers refuse unknown paths with 404; 410 comes from an application that knows the resource.
        return response.status_code == 410 or self.classify_status(response.status_code) not in (
            StatusClass.NOT_FOUND,
            StatusClass.METHOD_NOT_ALLOWED,
            StatusClass.NOT_IMPLEMENTED,
        )

    def parse_rejection(self, operation: APIOperation, case: Case, response: Response) -> tuple[Observation, ...]:
        """Field-level observations a rejection includes outside its body, e.g. gRPC status details. Default: none."""
        return ()

    def record_runtime_observations(
        self,
        *,
        store: ErrorFeedbackStore,
        recorder: ScenarioRecorder,
        case: Case,
        response: Response,
        transport_kwargs: dict[str, Any],
        cache_writer: CacheWriter | None = None,
    ) -> None:
        """Spec-specific runtime observations from a response (e.g. auth inference). Default: no-op."""

    @property
    def coverage_feedback_kinds(self) -> Set[ObservationKind]:
        """Kinds of error feedback that change what `iter_coverage_cases` generates."""
        return frozenset()

    @abstractmethod
    def iter_coverage_cases(
        self,
        operation: APIOperation,
        *,
        generation_modes: list[GenerationMode],
        generation_config: GenerationConfig,
        pool_pick: PoolPick | None = None,
        error_feedback: ErrorFeedbackStore | None = None,
        session: GenerationSession | None = None,
    ) -> Iterator[Case]:
        raise NotImplementedError

    def revalidate_case_metadata(self, case: Case) -> None:
        """Refresh case metadata after a container was modified; the default clears the dirty markers."""
        meta = case._meta
        assert meta is not None
        for location in list(meta._dirty):
            meta.clear_dirty(location)

    def get_operation_layers(self, operations: list[APIOperation]) -> list[list[APIOperation]]:
        """Partition operations into layers that dispatch in order; no layers keeps the given order."""
        return []

    def apply_stateful_inference(self, observations: Observations | None) -> StatefulInference:
        """Discover spec-specific stateful transitions; return the counts available."""
        return StatefulInference(inferred=0, total=0, selected=0)

    def compute_fuzz_operation_weights(self, operations: list[APIOperation]) -> dict[str, int]:
        """Return per-operation sampling weights for the fuzz phase; default is uniform."""
        return {operation.label: 1 for operation in operations}

    def iter_link_candidates(
        self,
        *,
        operation: APIOperation,
        case: Case,
        response: Response,
        operations_by_label: dict[str, APIOperation],
        excluded_labels: set[str],
    ) -> list[LinkCandidate]:
        """Requests that links make possible with values from `response`; empty for specs without links."""
        return []

    def label_link_values(self, case: Case, overrides: dict[str, Any]) -> None:
        """Mark `case` negative where values from a link candidate's `overrides` break the schema."""

    def record_link_outcome(
        self,
        *,
        calibration: LinkCalibrationState,
        response: Response,
        observations: tuple[Observation, ...],
        step_input: StepInput,
        recorder: ScenarioRecorder,
    ) -> None:
        """Score the link a stateful step followed by how the step went; a no-op for specs without links."""

    def linked_items(self, fields: Mapping[str, str], output: StepOutput) -> list[dict[str, LinkedField]]:
        """Values that a link with `fields` takes from `output`, one dictionary for each item of a returned list.

        Fields without a value are left out, and so are items without any.
        """
        raise NotImplementedError

    def resolve_link_value(
        self, location: ParameterLocation, definition: object, output: StepOutput, recorded: object
    ) -> object:
        """Take the value a link puts at `location` from `output` again, or `UNRESOLVABLE`.

        Of several matches, `recorded` wins if present.
        """
        raise NotImplementedError

    def read_link_value(
        self, case: Case, location: ParameterLocation, name: str, definition: object, parent_body: str
    ) -> object:
        """The value a link put at `name` in the recorded `case`, or `NOT_SET`; `parent_body` is the recorded parent response."""
        container = case.get_container(location)
        # A hook may have serialized the body already.
        return container.get(name, NOT_SET) if isinstance(container, MutableMapping) else NOT_SET

    def write_link_value(
        self, case: Case, location: ParameterLocation, name: str, recorded: object, value: object
    ) -> None:
        """Send `value` at `name` in place of `recorded`."""
        container = case.get_container(location)
        assert isinstance(container, MutableMapping)
        cast("MutableMapping[str, object]", container)[name] = value

    def iter_schema_warnings(self) -> list[SchemaWarning]:
        """Return spec-level static-analysis warnings collected from the schema."""
        return []

    def describe_unsatisfiable_operation(self, operation: APIOperation) -> str | None:
        """Return the error message naming the part of `operation` that accepts no value, if the spec can tell."""
        return None

    def find_unhealthy_parameter(self, operation: APIOperation, reason: HealthCheck) -> UnhealthyParameter | None:
        """Return the first parameter of `operation` that fails the `reason` health check, if the spec can tell."""
        return None

    def build_request_url(self, case: Case, base_url: str) -> str:
        """Construct the request URL by templating the case path onto `base_url`."""
        path = prepare_path(case.path, case.path_parameters).lstrip("/")
        if not base_url.endswith("/"):
            base_url += "/"
        # Double `%` in the wire-form base URL so `unquote` keeps escapes like `%3F` from turning into delimiters.
        return unquote(urljoin(base_url.replace("%", "%25"), quote(path)))

    def build_url_template(self, case: Case, base_url: str) -> str:
        """Construct the request URL like `build_request_url`, keeping path parameters as `{name}` placeholders."""
        return f"{base_url.rstrip('/')}{case.path}"

    def prepare_request_body(self, case: Case) -> Body:
        """Apply spec-specific transformations to a generated body before sending."""
        return case.body

    def body_with_credentials(self, case: Case) -> bytes | None:
        """Body of `case` with configured credentials that go inside of it, new for every call; `None` without them."""
        return None

    def response_end_detector(self, operation: APIOperation) -> Callable[[bytearray, bool], bool] | None:
        """Tells from the content so far, and whether the server went silent, that a response is complete.

        `None` if a response always ends with its HTTP body.
        """
        return None

    def evaluate_server_error(self, ctx: CheckContext, response: Response, case: Case) -> None:
        """Raise a failure if spec conventions flag the response as a server error, e.g. GraphQL 200 with `errors`."""

    def evaluate_auth(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        """Raise a failure if the operation responds successfully without the credentials the request sent.

        The default skips the check; specs that can tell whether credentials are enforced override it.
        """
        return True

    def server_error(self, case: Case, response: Response) -> ServerError:
        """The failure an error status reports; specs with status names or error origins, e.g. gRPC, override it."""
        # Checks also accept responses of other HTTP clients, which never have one
        exception = getattr(response, "app_exception", None)
        if exception is None:
            crash = parse_crash(response.content)
            if crash is None:
                return ServerError(operation=case.operation.label, status_code=response.status_code)
            return ServerError(
                operation=case.operation.label,
                status_code=response.status_code,
                message=crash.traceback,
                origin=crash.origin,
            )
        return ServerError(
            operation=case.operation.label,
            status_code=response.status_code,
            message=format_app_exception(exception, roots=application_roots(self.app)),
            origin=type(exception).__qualname__,
        )

    def evaluate_negative_data(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        """Raise a failure if the spec's conventions show that invalid data was accepted; the default does nothing."""
        return None

    def evaluate_positive_data(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        """Raise a failure if the spec's conventions show that valid data was rejected; the default does nothing."""
        return None

    def status_name_for_code(self, status_code: int) -> str | None:
        """Name the protocol gives a status code, or `None` when the code alone says it."""
        return None

    def classify_status(self, status_code: int) -> StatusClass:
        """What a response status code says about the call."""
        return http_status_class(status_code)

    def status_code_for(self, status_class: StatusClass) -> int:
        """The status code that names a status class in the protocol."""
        return HTTP_STATUS_CODES_BY_CLASS[status_class]

    def response_status_code(self, response: Response) -> int:
        """The status code describing what a response says, for specs that report failures in a successful response."""
        return response.status_code

    def response_status_class(self, response: Response) -> StatusClass:
        """What the status of a response says about the call."""
        return self.classify_status(self.response_status_code(response))

    def is_request_handled(self, response: Response) -> bool:
        """Whether the operation answered; refused credentials, rate limits and server errors do not show it."""
        status = self.response_status_class(response)
        return not (status.is_auth_failure or status is StatusClass.RATE_LIMITED or status.is_server_error)

    def is_response_status_expected(self, response: Response, expected_statuses: list[str]) -> bool:
        """Whether the response has a status described by one of the specification's configured status entries."""
        invalid = _invalid_status_values(tuple(expected_statuses))
        if invalid:
            self._raise_invalid_status_values(list(invalid))
        return response.status_code in expand_status_codes(expected_statuses)

    def _raise_invalid_status_values(self, invalid: list[str]) -> NoReturn:
        label = "value" if len(invalid) == 1 else "values"
        values = ", ".join(f"`{status}`" for status in invalid)
        raise ConfigError(f"Invalid status {label} {values} for {self.specification.name}")

    def operation_label_for_display(self, operation_label: str | None) -> str | None:
        """Return the API operation label when transport method and path are only protocol framing."""
        return None

    def hash_case(self, case: Case) -> int:
        """Hash of the request a case sends, ignoring its test case id."""
        # Unmasked values, as masked ones would make distinct cases collide.
        request = prepare_request(case, {SCHEMATHESIS_TEST_CASE_HEADER: "0"}, config=_NO_SANITIZATION)
        headers = tuple(sorted((name.lower(), value) for name, value in request.headers.items()))
        return hash((request.method, request.url, headers, request.body))

    def classify_call_outcome(self, case: Case, response: Response) -> CallOutcome:
        """Decide what the API did with a request containing positive test data."""
        outcome = dispatch_classify_call_outcome(self, case, response)
        if outcome is not None:
            return outcome
        return self.default_call_outcome(case, response)

    def default_call_outcome(self, case: Case, response: Response) -> CallOutcome:
        """Decide what the API did with a request containing positive test data, based on the status code.

        Specs that respond with 200 regardless of the outcome (e.g. GraphQL) override this to read the body.
        """
        status_code = response.status_code
        if 200 <= status_code < 300:
            return CallOutcome.ACCEPTED
        # A documented redirect serves the request; an undocumented one is usually a login page.
        if 300 <= status_code < 400:
            documented = case.operation.responses.status_codes
            if str(status_code) in documented or "3XX" in documented:
                return CallOutcome.ACCEPTED
        if is_uninformative_status(status_code):
            return CallOutcome.UNINFORMATIVE
        if status_code in MISSING_RESOURCE_STATUSES:
            return CallOutcome.UNREACHABLE
        if status_code == 409:
            return CallOutcome.CONFLICT
        if 400 <= status_code < 500:
            return CallOutcome.REJECTED
        return CallOutcome.UNINFORMATIVE

    def adapt_to_path_decoder_rejection(self) -> None:
        """React to the engine probe finding that the app rejects unsafe characters in URL paths."""
        self._probe_state.path_decoder_strict = True

    def as_strategy(
        self,
        generation_mode: GenerationMode = GenerationMode.POSITIVE,
        *,
        feedback: FeedbackSources | None = None,
        hooks: HookDispatcher | None = None,
        auth_storage: AuthStorage | None = None,
        path_parameters: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = NOT_SET,
        media_type: str | None = None,
        phase: TestPhase = TestPhase.FUZZING,
    ) -> SearchStrategy[Case]:
        """Create a Hypothesis strategy that generates test cases for all schema operations.

        Use with `@given` in non-Schemathesis tests.

        Args:
            generation_mode: Whether to generate positive or negative test data.
            feedback: Runtime signals that guide generation; defaults to constants extracted for this schema.
            hooks: Hooks applied to each generated case.
            auth_storage: Authentication applied to each generated case.
            path_parameters: Fixed path parameters; missing ones are generated.
            headers: Fixed headers; missing ones are generated.
            cookies: Fixed cookies; missing ones are generated.
            query: Fixed query parameters; missing ones are generated.
            body: Fixed request body.
            media_type: Media type of the request body.
            phase: Test phase the cases are generated for.

        Returns:
            Combined Hypothesis strategy for all valid operations in the schema.

        """
        from hypothesis import strategies as st

        _strategies = [
            operation.ok().as_strategy(
                generation_mode=generation_mode,
                feedback=feedback,
                hooks=hooks,
                auth_storage=auth_storage,
                path_parameters=path_parameters,
                headers=headers,
                cookies=cookies,
                query=query,
                body=body,
                media_type=media_type,
                phase=phase,
            )
            for operation in self.get_all_operations()
            if isinstance(operation, Ok)
        ]
        return st.one_of(_strategies)

    @abstractmethod
    def find_operation_by_label(self, label: str) -> APIOperation | None:
        raise NotImplementedError


@dataclass
class APIOperationMap(Mapping):
    _schema: BaseSchema
    _data: Mapping

    __slots__ = ("_schema", "_data")

    def __getitem__(self, item: str) -> APIOperation:
        return self._data[item]

    def __len__(self) -> int:
        return len(self._data)

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def as_strategy(
        self,
        generation_mode: GenerationMode = GenerationMode.POSITIVE,
        *,
        feedback: FeedbackSources | None = None,
        hooks: HookDispatcher | None = None,
        auth_storage: AuthStorage | None = None,
        path_parameters: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = NOT_SET,
        media_type: str | None = None,
        phase: TestPhase = TestPhase.FUZZING,
    ) -> SearchStrategy[Case]:
        """Create a Hypothesis strategy that generates test cases for all schema operations in this subset.

        Use with `@given` in non-Schemathesis tests.

        Args:
            generation_mode: Whether to generate positive or negative test data.
            feedback: Runtime signals that guide generation; defaults to constants extracted for this schema.
            hooks: Hooks applied to each generated case.
            auth_storage: Authentication applied to each generated case.
            path_parameters: Fixed path parameters; missing ones are generated.
            headers: Fixed headers; missing ones are generated.
            cookies: Fixed cookies; missing ones are generated.
            query: Fixed query parameters; missing ones are generated.
            body: Fixed request body.
            media_type: Media type of the request body.
            phase: Test phase the cases are generated for.

        Returns:
            Combined Hypothesis strategy for all valid operations in the schema.

        """
        from hypothesis import strategies as st

        _strategies = [
            operation.as_strategy(
                generation_mode=generation_mode,
                feedback=feedback,
                hooks=hooks,
                auth_storage=auth_storage,
                path_parameters=path_parameters,
                headers=headers,
                cookies=cookies,
                query=query,
                body=body,
                media_type=media_type,
                phase=phase,
            )
            for operation in self._data.values()
        ]
        return st.one_of(_strategies)


P = TypeVar("P", bound=OperationParameter)


@dataclass
class ParameterSet(Generic[P]):
    """A set of parameters for the same location."""

    items: list[P]

    __slots__ = ("items",)

    def __init__(self, items: list[P] | None = None) -> None:
        self.items = items or []

    def _repr_pretty_(self, *args: Any, **kwargs: Any) -> None: ...

    def add(self, parameter: P) -> None:
        self.items.append(parameter)

    def get(self, name: str) -> P | None:
        for parameter in self:
            if parameter.name == name:
                return parameter
        return None

    def __contains__(self, name: str) -> bool:
        return any(parameter.name == name for parameter in self.items)

    def __iter__(self) -> Generator[P, None, None]:
        yield from iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, item: int) -> P:
        return self.items[item]


class PayloadAlternatives(ParameterSet[P]):
    """A set of alternative payloads."""


R = TypeVar("R", bound=ResponsesContainer)
S = TypeVar("S")
SchemaT = TypeVar("SchemaT", bound="BaseSchema")


class UndeclaredResponses:
    """Responses of a specification that declares none per operation."""

    def find_by_status_code(self, status_code: int) -> None:
        return None

    def add(self, status_code: str, definition: dict[str, Any]) -> None:
        raise NotImplementedError

    @property
    def status_codes(self) -> tuple[str, ...]:
        return ()


@dataclass(repr=False)
class OperationDefinition:
    """API operation definition with references left unresolved, which prevents recursion errors."""

    raw: Any

    __slots__ = ("raw",)

    def _repr_pretty_(self, *args: Any, **kwargs: Any) -> None: ...


@dataclass(repr=False)
class APIOperation(Generic[P, R, S, SchemaT]):
    """An API operation (e.g., `GET /users`)."""

    # Excludes `basePath`: in `<scheme>://<host>/<basePath>/users`, `path` is `/users`.
    path: str
    method: LowercaseHttpMethod
    definition: OperationDefinition = field(repr=False)
    schema: SchemaT
    responses: R
    security: S
    label: str = ""
    app: Any = None
    base_url: str | None = None
    path_parameters: ParameterSet[P] = field(default_factory=ParameterSet)
    headers: ParameterSet[P] = field(default_factory=ParameterSet)
    cookies: ParameterSet[P] = field(default_factory=ParameterSet)
    query: ParameterSet[P] = field(default_factory=ParameterSet)
    body: PayloadAlternatives[P] = field(default_factory=PayloadAlternatives)
    filter_case_tracker: FilterCaseTracker | None = field(default=None, repr=False, compare=False)
    # Optional parameters left out because their schemas could not be parsed.
    skipped_parameters: list[SkippedParameter] = field(default_factory=list, repr=False, compare=False)
    # Schema errors in parts left out of an otherwise testable operation, reported while the rest is tested.
    schema_errors: list[InvalidSchema] = field(default_factory=list, repr=False, compare=False)
    # The schema sends this operation to another host than its own, which must not get the configured credentials.
    is_on_another_host: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.label:
            self.label = f"{self.method.upper()} {self.path}"

    def __repr__(self) -> str:
        return f"<APIOperation label={self.label!r}>"

    def _repr_pretty_(self, *args: Any, **kwargs: Any) -> None: ...

    def __deepcopy__(self, memo: dict) -> APIOperation[P, R, S, SchemaT]:
        return self

    def __hash__(self) -> int:
        return hash(self.label)

    def __eq__(self, value: object, /) -> bool:
        if not isinstance(value, APIOperation):
            return NotImplemented
        return self.label == value.label

    @property
    def full_path(self) -> str:
        return self.schema.get_full_path(self.path)

    @property
    def location_param(self) -> str:
        return self.schema.get_location_param(self)

    @property
    def tags(self) -> list[str] | None:
        return self.schema.get_tags(self)

    @property
    def has_skipped_required_body(self) -> bool:
        """The operation declares a required body and none of its media types could be parsed."""
        if self.body:
            # At least one media type is usable, so valid data can still be sent.
            return False
        return any(
            parameter.location == ParameterLocation.BODY.value and parameter.required
            for parameter in self.skipped_parameters
        )

    def is_testable_in(self, phase: str) -> bool:
        """Whether the given test phase can send this operation the data its schema describes."""
        # A required body with no usable schema rules out valid data; only coverage tests it, by omitting the body.
        return phase == TestPhase.COVERAGE or not self.has_skipped_required_body

    def iter_parameters(self) -> Iterator[P]:
        return chain(self.path_parameters, self.headers, self.cookies, self.query)

    def _lookup_container(self, location: str) -> ParameterSet[P] | PayloadAlternatives[P] | None:
        # Hand-rolled chain: a hot path, called per parameter of every operation.
        if location == "query" or location == "querystring":
            return self.query
        if location == "path":
            return self.path_parameters
        if location == "header":
            return self.headers
        if location == "cookie":
            return self.cookies
        if location == "body":
            return self.body
        return None

    def get_parameter_set(self, location: ParameterLocation) -> ParameterSet[P]:
        match location:
            case ParameterLocation.PATH:
                return self.path_parameters
            case ParameterLocation.HEADER:
                return self.headers
            case ParameterLocation.COOKIE:
                return self.cookies
            case ParameterLocation.QUERY:
                return self.query
        raise ValueError(f"`{location.value}` is not a parameter location")

    def add_parameter(self, parameter: P) -> None:
        # A malformed parameter gets here only with schema validation off; drop it and test the rest of the operation.
        container = self._lookup_container(parameter.location)
        if container is not None:
            container.add(parameter)

    def get_parameter(self, name: str, location: str) -> P | None:
        container = self._lookup_container(location)
        if container is not None:
            return container.get(name)
        return None

    def get_body_for_media_type(self, media_type: str | None) -> P | None:
        """The body declared for `media_type`, preferring an exact match over a media range or other parameters."""
        if media_type is None:
            return None
        for body in self.body:
            if body.media_type == media_type:
                return body
        return next(self.get_bodies_for_media_type(media_type), None)

    def get_bodies_for_media_type(self, media_type: str) -> Iterator[P]:
        target = media_types.parse(media_type)
        for body in self.body:
            if media_types.matches_parts(media_types.parse(body.media_type), target):
                yield body

    def as_strategy(
        self,
        generation_mode: GenerationMode = GenerationMode.POSITIVE,
        *,
        feedback: FeedbackSources | None = None,
        hooks: HookDispatcher | None = None,
        auth_storage: AuthStorage | None = None,
        path_parameters: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = NOT_SET,
        media_type: str | None = None,
        phase: TestPhase = TestPhase.FUZZING,
    ) -> SearchStrategy[Case]:
        """Create a Hypothesis strategy that generates test cases for this API operation.

        Use with `@given` in non-Schemathesis tests.

        Args:
            generation_mode: Whether to generate positive or negative test data.
            feedback: Runtime signals that guide generation; defaults to constants extracted for this schema.
            hooks: Hooks applied to each generated case.
            auth_storage: Authentication applied to each generated case.
            path_parameters: Fixed path parameters; missing ones are generated.
            headers: Fixed headers; missing ones are generated.
            cookies: Fixed cookies; missing ones are generated.
            query: Fixed query parameters; missing ones are generated.
            body: Fixed request body.
            media_type: Media type of the request body.
            phase: Test phase the cases are generated for.

        """
        from schemathesis.generation._hooks import apply_case_hooks
        from schemathesis.generation.hypothesis import setup

        setup()
        if feedback is None:
            from schemathesis.python._constants.orchestrator import make_constants_value_source

            feedback = FeedbackSources(constants_value_source=make_constants_value_source(self.schema))
        containers = {"path_parameters": path_parameters, "headers": headers, "cookies": cookies, "query": query}
        # Configured values win over passed ones, as they do when the CLI sends the request.
        configured = overrides.with_config_headers(self.schema.config, operation=self).as_strategy_kwargs()
        for name, values in configured.items():
            containers[name] = {**(containers[name] or {}), **values}
        strategy = self.schema.get_case_strategy(
            self,
            hooks=hooks,
            auth_storage=auth_storage,
            generation_mode=generation_mode,
            feedback=feedback,
            body=body,
            media_type=media_type,
            phase=phase,
            **containers,
        )
        return apply_case_hooks(strategy, self, local=hooks)

    def get_strategies_from_examples(
        self, feedback: FeedbackSources = NO_FEEDBACK, **kwargs: Any
    ) -> list[SearchStrategy[Case]]:
        return self.schema.get_strategies_from_examples(self, feedback=feedback, **kwargs)

    def get_parameter_serializer(self, location: str) -> Callable | None:
        return self.schema.get_parameter_serializer(self, location)

    def get_parameter_serializers(self) -> dict[str, Callable]:
        """Return all per-container parameter serializers defined on this operation."""
        serializers: dict[str, Callable] = {}
        for location, container in LOCATION_TO_CONTAINER.items():
            serializer = self.get_parameter_serializer(location)
            if serializer is not None:
                serializers[container] = serializer
        return serializers

    def prepare_multipart(
        self, form_data: dict[str, Any], media_type: str, selected_content_types: dict[str, str] | None = None
    ) -> tuple[list | None, dict[str, Any] | None]:
        return self.schema.prepare_multipart(form_data, self, media_type, selected_content_types=selected_content_types)

    def validate_response(
        self,
        response: Response | httpx.Response | httpx2.Response | requests.Response | TestResponse,
        *,
        case: Case | None = None,
    ) -> bool | None:
        """Validate a response against the API schema.

        Args:
            response: The HTTP response to validate. Can be a `requests.Response`,
                `httpx.Response`, `httpx2.Response`, `werkzeug.test.TestResponse`, or `schemathesis.Response`.
            case: The generated test case related to the provided response.

        Raises:
            FailureGroup: If the response does not conform to the schema.

        """
        self.schema.validate_response(self, Response.from_any(response), case=case)
        return None

    def is_valid_response(
        self, response: Response | httpx.Response | httpx2.Response | requests.Response | TestResponse
    ) -> bool:
        """Check if the provided response is valid against the API schema.

        Args:
            response: The HTTP response to validate. Can be a `requests.Response`,
                `httpx.Response`, `httpx2.Response`, `werkzeug.test.TestResponse`, or `schemathesis.Response`.

        Returns:
            `True` if response is valid, `False` otherwise.

        """
        try:
            self.validate_response(response)
            return True
        except (AssertionError, FailureGroup):
            return False

    def Case(
        self,
        *,
        method: HttpMethod | None = None,
        path_parameters: dict[str, Any] | None = None,
        headers: dict[str, Any] | CaseInsensitiveDict | None = None,
        cookies: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Body = NOT_SET,
        media_type: str | None = None,
        multipart_content_types: dict[str, str] | None = None,
        _meta: CaseMetadata | None = None,
    ) -> Case:
        """Create a test case with specific data instead of generated values.

        Args:
            method: Override HTTP method.
            path_parameters: Override path variables.
            headers: Override HTTP headers.
            cookies: Override cookies.
            query: Override query parameters.
            body: Override request body.
            media_type: Override media type.
            multipart_content_types: Selected content types for multipart form properties.

        """
        return self.schema.make_case(
            operation=self,
            method=method,
            path_parameters=path_parameters or {},
            headers=headers,
            cookies=cookies or {},
            query=query or {},
            body=body,
            media_type=media_type,
            multipart_content_types=multipart_content_types,
            meta=_meta,
        )
