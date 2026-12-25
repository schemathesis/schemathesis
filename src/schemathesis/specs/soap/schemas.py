from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NoReturn, Self
from urllib.parse import SplitResult, urlsplit, urlunsplit

from typing_extensions import override

from schemathesis.core import NOT_SET, Body, NotSet, Specification
from schemathesis.core.errors import IncorrectUsage, InvalidSchema, OperationNotFound, not_found_message
from schemathesis.core.result import Err, Ok, Result
from schemathesis.core.statistic import ApiStatistic
from schemathesis.filters import FilterUsage, OperationContext
from schemathesis.generation import GenerationMode
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.meta import TestPhase
from schemathesis.schemas import APIOperation, APIOperationMap, BaseSchema, OperationDefinition, UndeclaredResponses
from schemathesis.specs.soap.wsdl import (
    Definitions,
    Operation,
    UndeclaredMessage,
    UnsupportedMessage,
    request_message,
    tested_operations,
)

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.auths import AuthContext, AuthStorage
    from schemathesis.config import GenerationConfig
    from schemathesis.core.error_feedback import ErrorFeedbackStore
    from schemathesis.core.spec import ApiSchema
    from schemathesis.filters import FilterSet
    from schemathesis.generation.case import Case
    from schemathesis.generation.coverage import GenerationSession
    from schemathesis.generation.stateful.state_machine import APIStateMachine
    from schemathesis.hooks import HookDispatcher
    from schemathesis.resources import ResourcePool


@dataclass(eq=False, repr=False)
class SoapSchema(BaseSchema):
    definitions: Definitions = field(default_factory=lambda: Definitions(name="", operations=[]))

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}>"

    @override
    def __post_init__(self) -> None:
        super().__post_init__()
        operations = tested_operations(self.definitions)
        names = Counter(f"{operation.owner}.{operation.name}" for operation in operations)
        # Tested operations by label, in declaration order.
        self.operations: dict[str, Operation] = {}
        for operation in operations:
            label = f"{operation.owner}.{operation.name}"
            # Port types of one service may repeat operation names.
            if names[label] > 1 and operation.port is not None:
                label = f"{operation.owner}.{operation.port}.{operation.name}"
            self.operations.setdefault(label, operation)

    @override
    def clone(self, *, test_function: Callable | NotSet = NOT_SET, filter_set: FilterSet | NotSet = NOT_SET) -> Self:
        cloned = super().clone(test_function=test_function, filter_set=filter_set)
        # The description never changes, so clones share it.
        cloned.definitions = self.definitions
        cloned.operations = self.operations
        return cloned

    @property
    @override
    def specification(self) -> Specification:
        return Specification.soap(version="")

    @property
    @override
    def title(self) -> str | None:
        return self.definitions.name or None

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(dict.fromkeys(operation.owner for operation in self.operations.values()))

    @override
    def _get_operation_map(self, key: str) -> APIOperationMap:
        operations = {
            label.removeprefix(f"{key}."): self._build_operation(label, operation)
            for label, operation in self.operations.items()
            if operation.owner == key
        }
        if not operations:
            raise KeyError(key)
        return APIOperationMap(self, operations)

    @override
    def on_missing_operation(self, item: str, exc: KeyError) -> NoReturn:
        raise OperationNotFound(message=not_found_message(item, "service", list(self)), item=item) from exc

    @override
    def find_operation_by_label(self, label: str) -> APIOperation | None:
        raise NotImplementedError

    @override
    def apply_auth(self, case: Case, context: AuthContext) -> bool:
        raise NotImplementedError

    @override
    def declared_base_path(self) -> str:
        return next((urlsplit(address).path for address in self._declared_addresses()), "")

    def _declared_addresses(self) -> list[str]:
        return list(dict.fromkeys(operation.address for operation in self.operations.values() if operation.address))

    @property
    @override
    def declared_base_url(self) -> str | None:
        addresses = self._declared_addresses()
        return addresses[0] if len(addresses) == 1 and _host(urlsplit(addresses[0])) is not None else None

    @override
    def _build_base_url(self) -> str:
        if self.app is not None:
            return ""
        location = urlsplit(self.location or "")
        base_url = location
        if location.scheme in ("http", "https"):
            # A description can list hosts other than the one that served it, such as production next to test.
            addresses = self._declared_addresses()
            for address in addresses:
                parts = urlsplit(address)
                host = _host(parts)
                if host is None:
                    raise IncorrectUsage(
                        f"The WSDL declares the address {address}, which is not a valid URL. "
                        "Pass the address of the service with `--url`"
                    )
                if host != _host(location):
                    option = f"--url {address}" if len(addresses) == 1 else f"--origin {parts.scheme}://{parts.netloc}"
                    raise IncorrectUsage(
                        f"The WSDL declares the address {address}, which is not on the host it was loaded "
                        f"from. Pass `{option}` if that is your target."
                    )
            # A proxy in front of the service can add TLS that the declared address does not mention.
            if addresses and urlsplit(addresses[0]).scheme == "https":
                base_url = urlsplit(addresses[0])
        return urlunsplit((base_url.scheme, base_url.netloc, "", "", ""))

    def _is_endpoint_configured(self) -> bool:
        """Whether the base URL stands for the whole address of every operation.

        One built from an origin replaces only the host of the declared addresses.
        """
        base_url, origin = self.config.base_url, self.config.origin
        if not base_url:
            return False
        return origin is None or base_url != origin.rstrip("/") + self.declared_base_path().rstrip("/")

    def _path_of(self, operation: Operation) -> str:
        if self.config.base_url and self._is_endpoint_configured():
            return urlsplit(self.config.base_url).path
        return urlsplit(operation.address or "").path

    @override
    def get_tags(self, operation: APIOperation) -> list[str] | None:
        return [operation.definition.raw.owner]

    @override
    def is_deprecated(self, operation: APIOperation) -> bool:
        return False

    @override
    def create_extra_data_source(self) -> None:
        raise NotImplementedError

    @override
    def _measure_statistic(self) -> ApiStatistic:
        statistic = ApiStatistic()
        usage = FilterUsage(self.filter_set)
        for label, operation in self.operations.items():
            statistic.operations.total += 1
            api_operation = self._build_operation(label, operation)
            if not self._should_skip(api_operation):
                statistic.operations.selected += 1
            usage.record(OperationContext(operation=api_operation))
        statistic.unmatched_filters = usage.results()
        return statistic

    @override
    def get_all_operations(self) -> Generator[Result[APIOperation, InvalidSchema], None, None]:
        for label, operation in self.operations.items():
            api_operation = self._build_operation(label, operation)
            if self._should_skip(api_operation):
                continue
            if not operation.address and not self._is_endpoint_configured():
                yield Err(
                    InvalidSchema(
                        f"The WSDL has no address for `{label}`. Pass the address of the service with `--url`",
                        path=label,
                    )
                )
                continue
            try:
                request_message(operation)
            except UnsupportedMessage as exc:
                yield Err(_unsupported(label, exc))
            else:
                yield Ok(api_operation)

    def _build_operation(self, label: str, operation: Operation) -> APIOperation:
        return APIOperation(
            base_url=self.get_base_url(),
            path=self._path_of(operation),
            label=label,
            method="post",
            app=self.app,
            schema=self,
            responses=UndeclaredResponses(),
            security=None,
            definition=OperationDefinition(raw=operation),
        )

    @override
    def _case_media_type(self, operation: APIOperation, body: Body, media_type: str | None) -> str | None:
        raise NotImplementedError

    @override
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

    @override
    def iter_coverage_cases(
        self,
        operation: APIOperation,
        *,
        generation_modes: list[GenerationMode],
        generation_config: GenerationConfig,
        extra_data_source: ResourcePool | None = None,
        error_feedback: ErrorFeedbackStore | None = None,
        session: GenerationSession | None = None,
    ) -> Iterator[Case]:
        raise NotImplementedError

    @override
    def as_state_machine(self) -> type[APIStateMachine]:
        raise NotImplementedError


def _host(address: SplitResult) -> tuple[str | None, int | None] | None:
    """Host and port of an address, without the port when it is the default one; `None` if the port is not a number."""
    default = {"http": 80, "https": 443}.get(address.scheme)
    try:
        port = address.port
    except ValueError:
        return None
    return address.hostname, None if port == default else port


def _unsupported(label: str, exc: UnsupportedMessage) -> InvalidSchema:
    if isinstance(exc, UndeclaredMessage):
        return InvalidSchema(f"The WSDL does not describe the request of `{label}`: {exc.reason}", path=label)
    return InvalidSchema(f"Schemathesis cannot generate requests for `{label}`: unsupported {exc.reason}", path=label)


if TYPE_CHECKING:
    # mypy fails here when the schema drifts from the `ApiSchema` protocol
    def _verify_api_schema_protocol(schema: SoapSchema) -> ApiSchema:
        return schema
