from __future__ import annotations

import string
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NoReturn, Self
from urllib.parse import SplitResult, quote, urlsplit, urlunsplit

from hypothesis import strategies as st
from typing_extensions import override

from schemathesis import auths
from schemathesis.core import NOT_SET, Body, NotSet, Specification
from schemathesis.core.control import SkipTest
from schemathesis.core.errors import (
    IncorrectUsage,
    InvalidSchema,
    OperationNotFound,
    SerializationError,
    not_found_message,
)
from schemathesis.core.failures import ServerError
from schemathesis.core.result import Err, Ok, Result
from schemathesis.core.schema_analysis import SchemaWarning, UnsupportedFieldWarning
from schemathesis.core.statistic import ApiStatistic, StatefulInference
from schemathesis.core.timing import Instant
from schemathesis.core.transforms import UNRESOLVABLE
from schemathesis.core.transport import CallOutcome, Response, expand_status_codes
from schemathesis.filters import FilterUsage, OperationContext
from schemathesis.generation import GenerationMode
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.hypothesis.reporting import UnsatisfiableSchema
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY
from schemathesis.generation.meta import PhaseInfo, TestPhase, build_phase_data, uniform_metadata
from schemathesis.hooks import HookContext, apply_to_all_dispatchers
from schemathesis.schemas import APIOperation, APIOperationMap, BaseSchema, OperationDefinition, UndeclaredResponses
from schemathesis.specs.soap import validation
from schemathesis.specs.soap.converter import RequestSchema, request_schema
from schemathesis.specs.soap.envelope import MalformedEnvelope, read_envelope, write_envelope
from schemathesis.specs.soap.faults import FaultKind, classify, origin
from schemathesis.specs.soap.formats import alphabet, message_values
from schemathesis.specs.soap.stateful import create_state_machine, infer_links, response_value
from schemathesis.specs.soap.wsdl import (
    Definitions,
    Operation,
    UndeclaredMessage,
    UnsupportedMessage,
    tested_operations,
)

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.auths import AuthContext, AuthStorage
    from schemathesis.config import GenerationConfig
    from schemathesis.core.error_feedback import ErrorFeedbackStore
    from schemathesis.core.parameters import ContainerName
    from schemathesis.core.spec import ApiSchema
    from schemathesis.engine.link_calibration import LinkCalibrationState
    from schemathesis.engine.observations import Observations
    from schemathesis.filters import FilterSet
    from schemathesis.generation.case import Case
    from schemathesis.generation.coverage import GenerationSession
    from schemathesis.generation.stateful.state_machine import APIStateMachine, StepOutput
    from schemathesis.hooks import HookDispatcher
    from schemathesis.resources import ResourcePool
    from schemathesis.specs.soap.envelope import Fault

MEDIA_TYPES = {"1.1": "text/xml; charset=utf-8", "1.2": "application/soap+xml; charset=utf-8"}
# Status codes that stand for what a fault code says, whatever status the fault arrived with.
REJECTION_STATUS = 400
# Status codes that say more than a fault code: credentials or the request rate are wrong, not the data.
ACCESS_STATUSES = (401, 403, 429)
SERVER_ERROR_STATUS = 500


@dataclass(eq=False, repr=False)
class SoapSchema(BaseSchema):
    definitions: Definitions = field(default_factory=lambda: Definitions(name="", operations=[]))
    # Request schemas by operation label, or why there is none.
    _request_schemas: dict[str, RequestSchema | UnsupportedMessage] = field(default_factory=dict)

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
        cloned._request_schemas = self._request_schemas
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
        operation = self.operations.get(label)
        return self._build_operation(label, operation) if operation is not None else None

    @override
    def apply_auth(self, case: Case, context: AuthContext) -> bool:
        return False

    @override
    def get_full_path(self, path: str) -> str:
        return path

    @property
    @override
    def base_path(self) -> str:
        if self.config.base_url:
            return urlsplit(self.config.base_url).path
        return self.declared_base_path()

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
    def base_url_option(self, base_path: str) -> str:
        parts = urlsplit(self.config.base_url or "")
        origin = f"{parts.scheme}://{parts.netloc}"
        # A base URL is the endpoint of every operation, an origin keeps their paths.
        return f"--url {origin}{base_path}" if len(self._declared_addresses()) == 1 else f"--origin {origin}"

    def _is_endpoint_configured(self) -> bool:
        """Whether the base URL stands for the whole address of every operation.

        One built from an origin replaces only the host of the declared addresses.
        """
        base_url, origin = self.config.base_url, self.config.origin
        if not base_url:
            return False
        return origin is None or base_url != origin.rstrip("/") + self.declared_base_path().rstrip("/")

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

    def _path_of(self, operation: Operation) -> str:
        if self.config.base_url and self._is_endpoint_configured():
            return urlsplit(self.config.base_url).path
        return urlsplit(operation.address or "").path

    @override
    def build_request_url(self, case: Case, base_url: str) -> str:
        parts = list(urlsplit(base_url))
        if base_url != case.operation.base_url and parts[2].strip("/"):
            # Given for this request only, as its whole address.
            return base_url
        parts[2] = case.path
        if not self._is_endpoint_configured():
            parts[3] = urlsplit(case.operation.definition.raw.address or "").query
        return urlunsplit(parts)

    @override
    def build_url_template(self, case: Case, base_url: str) -> str:
        return self.build_request_url(case, base_url)

    # Every operation of a port is sent as `POST` to one address; its label identifies it.
    @override
    def get_location_param(self, operation: APIOperation) -> str:
        return operation.label

    @override
    def operation_label_for_display(self, operation_label: str | None) -> str | None:
        return operation_label

    @override
    def get_tags(self, operation: APIOperation) -> list[str] | None:
        return [operation.definition.raw.owner]

    @override
    def is_deprecated(self, operation: APIOperation) -> bool:
        return False

    @override
    def create_extra_data_source(self) -> None:
        return None

    @override
    def _measure_statistic(self) -> ApiStatistic:
        statistic = ApiStatistic()
        usage = FilterUsage(self.filter_set) if not self.filter_set.is_empty() else None
        for label, operation in self.operations.items():
            statistic.operations.total += 1
            api_operation = self._build_operation(label, operation)
            if not self._should_skip(api_operation):
                statistic.operations.selected += 1
            if usage is not None:
                usage.record(OperationContext(operation=api_operation))
        if usage is not None:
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
                self.request_schema(label)
            except UnsupportedMessage as exc:
                yield Err(_unsupported(label, exc))
            else:
                yield Ok(api_operation)

    @override
    def iter_schema_warnings(self) -> list[SchemaWarning]:
        return [
            UnsupportedFieldWarning(operation_label=label, field=member, reason=f"{reason} is not supported")
            for result in self.get_all_operations()
            if isinstance(result, Ok)
            for label in (result.ok().label,)
            for member, reason in self.request_schema(label).omitted.items()
        ]

    def request_schema(self, label: str) -> RequestSchema:
        """Schema of the request body values of an operation; raises `UnsupportedMessage`."""
        if label not in self._request_schemas:
            try:
                self._request_schemas[label] = request_schema(self.operations[label])
            except UnsupportedMessage as exc:
                self._request_schemas[label] = exc
        schema = self._request_schemas[label]
        if isinstance(schema, UnsupportedMessage):
            raise schema
        return schema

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
        raw: Operation = operation.definition.raw
        declared = MEDIA_TYPES[raw.soap_version]
        if raw.soap_version == "1.2" and raw.action:
            return f'{declared}; action="{_header_value(raw.action)}"'
        return declared

    @override
    def make_case(self, *, operation: APIOperation, **kwargs: Any) -> Case:
        case = super().make_case(operation=operation, **kwargs)
        raw: Operation = operation.definition.raw
        if raw.soap_version == "1.1":
            # Also what tells apart the requests of two operations that take the same message.
            case.headers.setdefault("SOAPAction", f'"{_header_value(raw.action)}"')
        return case

    @override
    def prepare_request_body(self, case: Case) -> Body:
        body = case.body
        if isinstance(body, (NotSet, bytes)):
            return body
        try:
            return write_envelope(case.operation.definition.raw, body)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise SerializationError(
                f"Cannot write the request body of `{case.operation.label}` as its message: {exc!r}"
            ) from None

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
        for name, value in (("query", query), ("cookies", cookies), ("path_parameters", path_parameters)):
            if value:
                raise IncorrectUsage(f"`{name}` is not supported for SOAP operations")
        generation = self.config.generation_for(operation=operation, phase=phase.value)
        if isinstance(body, NotSet):
            try:
                schema = self.request_schema(operation.label).schema
            except UnsupportedMessage as exc:
                raise _unsupported(operation.label, exc) from None
            bodies: SearchStrategy[Body]
            if schema is None:
                # An empty value makes the transport send the envelope.
                bodies = st.just({})
            else:
                bodies = message_values(schema, alphabet(allow_x00=generation.allow_x00, codec=generation.codec))
        else:
            bodies = st.just(body)
        return soap_cases(
            operation=operation,
            bodies=bodies,
            hooks=hooks,
            auth_storage=auth_storage,
            skip=generation_mode.is_negative and generation.modes == [GenerationMode.NEGATIVE],
            headers=headers,
            phase=phase,
        )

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
        return create_state_machine(self)

    @override
    def build_state_machine(
        self,
        *,
        feedback: FeedbackSources,
        link_calibration: LinkCalibrationState | None,
    ) -> type[APIStateMachine]:
        return create_state_machine(self, feedback)

    @override
    def apply_stateful_inference(self, observations: Observations | None) -> StatefulInference:
        count = len(infer_links([result.ok() for result in self.get_all_operations() if isinstance(result, Ok)]))
        return StatefulInference(inferred=count, total=count, selected=count)

    @override
    def resolve_link_value(self, definition: object, output: StepOutput, recorded: object) -> object:
        assert isinstance(definition, str)
        value = response_value(output.case.operation, output.response, definition)
        return UNRESOLVABLE if value is None else value

    def _fault(self, response: Response) -> Fault | None:
        try:
            return read_envelope(response).fault
        except MalformedEnvelope:
            return None

    @override
    def default_call_outcome(self, case: Case, response: Response) -> CallOutcome:
        fault = self._fault(response)
        if fault is None:
            return super().default_call_outcome(case, response)
        # Faults usually arrive with status 500, so the fault code says whether the data was refused.
        return CallOutcome.REJECTED if classify(fault) is FaultKind.REJECTION else CallOutcome.UNINFORMATIVE

    @override
    def response_status_code(self, response: Response) -> int:
        fault = self._fault(response)
        if fault is not None:
            kind = classify(fault)
            if kind is FaultKind.REJECTION:
                return response.status_code if response.status_code in ACCESS_STATUSES else REJECTION_STATUS
            if kind is FaultKind.SERVER_ERROR:
                return SERVER_ERROR_STATUS
        return response.status_code

    @override
    def is_response_status_expected(self, response: Response, expected_statuses: list[str]) -> bool:
        is_expected = super().is_response_status_expected(response, expected_statuses)
        fault = self._fault(response)
        if fault is None:
            return is_expected
        return (
            classify(fault) is not FaultKind.SERVER_ERROR
            or SERVER_ERROR_STATUS in expand_status_codes(expected_statuses)
            or (is_expected and response.status_code >= 500)
        )

    @override
    def server_error(self, case: Case, response: Response) -> ServerError:
        fault = self._fault(response)
        if fault is None:
            return super().server_error(case, response)
        code = "/".join([fault.code, *fault.subcodes])
        return ServerError(
            operation=case.operation.label,
            status_code=response.status_code,
            message=f"SOAP fault `{code}`: {fault.reason}",
            origin=origin(fault),
        )

    @override
    def validate_response(
        self, operation: APIOperation, response: Response, *, case: Case | None = None
    ) -> bool | None:
        validation.validate_response(operation.label, operation.definition.raw, response)
        return None


def _host(address: SplitResult) -> tuple[str | None, int | None] | None:
    """Host and port of an address, without the port when it is the default one; `None` if the port is not a number."""
    default = {"http": 80, "https": 443}.get(address.scheme)
    try:
        port = address.port
    except ValueError:
        return None
    return address.hostname, None if port == default else port


def _header_value(action: str) -> str:
    """The action as a header can carry it: headers have no characters outside Latin-1, and URIs escape them."""
    try:
        action.encode("latin-1")
    except UnicodeEncodeError:
        return quote(action, safe=string.punctuation)
    return action


def _unsupported(label: str, exc: UnsupportedMessage) -> InvalidSchema:
    if isinstance(exc, UndeclaredMessage):
        return InvalidSchema(f"The WSDL does not describe the request of `{label}`: {exc.reason}", path=label)
    return InvalidSchema(f"Schemathesis cannot generate requests for `{label}`: unsupported {exc.reason}", path=label)


@st.composite
def soap_cases(
    draw: Callable,
    *,
    operation: APIOperation,
    bodies: SearchStrategy[Any],
    hooks: HookDispatcher | None,
    auth_storage: AuthStorage | None,
    skip: bool,
    headers: dict[str, Any] | None,
    phase: TestPhase,
) -> Case:
    if skip:
        raise SkipTest("Negative test cases are not available for SOAP operations")
    started_at = Instant()
    hook_context = HookContext(operation=operation)
    bodies = apply_to_all_dispatchers(
        operation, hook_context, hooks, bodies, "body", generation_mode=GenerationMode.POSITIVE
    )
    if bodies is EMPTY_STRATEGY:
        raise UnsatisfiableSchema(
            f"Cannot generate test data for `{operation.label}`\n\nNo value satisfies the schema of its request message"
        )
    body = draw(bodies)

    def draw_parameters(container: ContainerName, value: dict[str, Any] | None = None) -> dict[str, Any] | None:
        return draw(
            apply_to_all_dispatchers(
                operation, hook_context, hooks, st.just(value), container, generation_mode=GenerationMode.POSITIVE
            )
        )

    case = operation.Case(
        headers=draw_parameters("headers", headers),
        # A WSDL declares none of these, so only hooks set them.
        cookies=draw_parameters("cookies"),
        query=draw_parameters("query"),
        path_parameters=draw_parameters("path_parameters"),
        body=body,
        _meta=uniform_metadata(
            mode=GenerationMode.POSITIVE,
            phase=PhaseInfo(name=phase, data=build_phase_data(phase, "Positive test case")),
            generation_time=started_at.elapsed,
        ),
    )
    auths.set_on_case(case, auths.AuthContext(operation=operation, app=operation.app), auth_storage)
    return case


if TYPE_CHECKING:
    # mypy fails here when the schema drifts from the `ApiSchema` protocol
    def _verify_api_schema_protocol(schema: SoapSchema) -> ApiSchema:
        return schema
