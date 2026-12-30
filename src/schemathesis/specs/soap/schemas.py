from __future__ import annotations

import string
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from typing import TYPE_CHECKING, Any, NoReturn, Self
from urllib.parse import SplitResult, quote, urlsplit, urlunsplit

from hypothesis import strategies as st
from typing_extensions import override

from schemathesis.checks import Inconclusive, SentRequest
from schemathesis.core import NOT_SET, Body, NotSet, Specification
from schemathesis.core.errors import (
    IncorrectUsage,
    InvalidSchema,
    OperationNotFound,
    SerializationError,
    not_found_message,
)
from schemathesis.core.failures import AcceptedNegativeData, ServerError
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.result import Err, Ok, Result
from schemathesis.core.schema_analysis import SchemaWarning, UnsupportedFieldWarning
from schemathesis.core.statistic import ApiStatistic, StatefulInference
from schemathesis.core.transforms import UNRESOLVABLE, split_body_path
from schemathesis.core.transport import CallOutcome, Response, expand_status_codes
from schemathesis.filters import FilterUsage, OperationContext
from schemathesis.generation import GenerationMode
from schemathesis.generation.body_cases import body_cases
from schemathesis.generation.body_overrides import build_body_override_overlay_strategy, configured_body_values
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY
from schemathesis.generation.meta import ComponentInfo, TestPhase
from schemathesis.generation.stateful.links import link_candidate, usable_links
from schemathesis.openapi.checks import RejectedPositiveData
from schemathesis.schemas import APIOperation, APIOperationMap, BaseSchema, OperationDefinition, UndeclaredResponses
from schemathesis.specs.soap.authentication import check_credentials_are_required
from schemathesis.specs.soap.configuration import fixed_body_values, with_fixed_values
from schemathesis.specs.soap.content import members_of, read_headers
from schemathesis.specs.soap.converter import ANY_TYPE, HEADERS_KEY, RequestSchema, request_schema
from schemathesis.specs.soap.database_errors import DatabaseError, find_database_error
from schemathesis.specs.soap.envelope import InvalidValue, add_headers, write_envelope
from schemathesis.specs.soap.faults import Fault, FaultKind
from schemathesis.specs.soap.formats import alphabet, message_values
from schemathesis.specs.soap.negative import allow_values_written_as_text, invalid_bodies, negative_cases
from schemathesis.specs.soap.responses import (
    MalformedEnvelope,
    is_read_by_checks,
    is_sent_before_service,
    read_envelope,
    read_fault,
    read_message,
    sent_values,
    validate_envelope,
)
from schemathesis.specs.soap.security import SECURITY_HEADER, write_login
from schemathesis.specs.soap.stateful import (
    LinkedValues,
    create_state_machine,
    infer_links,
    linked_items,
    response_types,
    response_value,
    value_in_request,
    with_values,
)
from schemathesis.specs.soap.text_forms import FORM_DESCRIPTIONS, text_forms
from schemathesis.specs.soap.validation import describe_violations, has_declared_detail, validate_message
from schemathesis.specs.soap.wsdl import (
    Definitions,
    Operation,
    UndeclaredMessage,
    UnsupportedMessage,
    tested_operations,
)
from schemathesis.transport.prepare import replaces_body

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from hypothesis.strategies import SearchStrategy
    from xmlschema.validators import XsdAttribute, XsdElement, XsdType

    from schemathesis.auths import AuthContext, AuthStorage
    from schemathesis.checks import CheckContext
    from schemathesis.config import GenerationConfig
    from schemathesis.core.error_feedback import ErrorFeedbackStore
    from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue
    from schemathesis.core.parameters import ContainerName
    from schemathesis.core.spec import ApiSchema
    from schemathesis.engine.link_calibration import LinkCalibrationState
    from schemathesis.engine.observations import Observations
    from schemathesis.filters import FilterSet
    from schemathesis.generation.case import Case
    from schemathesis.generation.coverage import GenerationSession
    from schemathesis.generation.jsonschema.context import Alphabet
    from schemathesis.generation.stateful.links import BodyLink, LinkedField
    from schemathesis.generation.stateful.state_machine import APIStateMachine, LinkCandidate, StepOutput
    from schemathesis.generation.value import GeneratedValue
    from schemathesis.hooks import HookDispatcher
    from schemathesis.resources import ResourcePool

MEDIA_TYPES = {"1.1": "text/xml; charset=utf-8", "1.2": "application/soap+xml; charset=utf-8"}
# Statuses that stand for what a fault says. HTTP bindings send most faults with status 500.
_FAULT_STATUSES = {FaultKind.REJECTION: 400, FaultKind.UNAUTHENTICATED: 401}
SERVER_ERROR_STATUS = 500
# Rejections that are not about the data in the request.
ACCESS_STATUSES = (401, 403, 429)


@dataclass(slots=True)
class _Refusal:
    message: str
    # What tells it apart from other refusals.
    origin: str


@dataclass(eq=False, repr=False)
class SoapSchema(BaseSchema):
    definitions: Definitions = field(default_factory=lambda: Definitions(name="", operations=[]))
    # Request schemas by operation label, or why there is none.
    _request_schemas: dict[str, RequestSchema | UnsupportedMessage] = field(default_factory=dict)
    # Request bodies that break the schema of an operation, by its label and the options they depend on.
    _invalid_values: dict[tuple[str, Alphabet, bool], SearchStrategy[GeneratedValue]] = field(default_factory=dict)
    # Types and attributes of the response values links can read, by operation label and path.
    _response_types: dict[str, dict[str, XsdType | XsdAttribute]] = field(default_factory=dict)
    # Values of enumerations in the request of an operation, by its label.
    _listed_values: dict[str, set[str]] = field(default_factory=dict)
    # Operations that leave responses open after the envelope, e.g. to send notifications later.
    _left_open: set[str] = field(default_factory=set)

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
        # Elements in the details of declared faults, by name.
        self._declared_faults: dict[str, XsdElement] = {
            element.name: element
            for operation in operations
            for element in operation.faults.values()
            if element is not None
        }
        chosen = {
            element.name
            for operation in operations
            if len(operation.faults) > 1
            for element in operation.faults.values()
            if element is not None
        }
        # Those that no operation declares next to another fault.
        self._only_faults = {name: element for name, element in self._declared_faults.items() if name not in chosen}

    @override
    def clone(self, *, test_function: Callable | NotSet = NOT_SET, filter_set: FilterSet | NotSet = NOT_SET) -> Self:
        cloned = super().clone(test_function=test_function, filter_set=filter_set)
        # The description never changes, so clones share it.
        cloned.definitions = self.definitions
        cloned.operations = self.operations
        cloned._request_schemas = self._request_schemas
        cloned._invalid_values = self._invalid_values
        cloned._response_types = self._response_types
        cloned._listed_values = self._listed_values
        cloned._left_open = self._left_open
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
    def get_location_param(self, operation: APIOperation) -> str:
        return operation.label

    @override
    def apply_auth(self, case: Case, context: AuthContext) -> bool:
        return False

    @override
    def get_full_path(self, path: str) -> str:
        return path

    @override
    def declared_base_path(self) -> str:
        # Every operation has its own address with a full path.
        return ""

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
        """Whether the base URL is the whole address of every operation; without a path, it replaces only their host."""
        return bool(urlsplit(self.config.base_url or "").path.strip("/"))

    def _path_of(self, operation: Operation) -> str:
        address = self.config.base_url if self._is_endpoint_configured() else operation.address
        return urlsplit(address or "").path or "/"

    @override
    def build_request_url(self, case: Case, base_url: str) -> str:
        parts = urlsplit(base_url)
        if base_url != case.operation.base_url and parts.path.strip("/"):
            # Given for this request only, as its whole address.
            return base_url
        address = self.config.base_url if self._is_endpoint_configured() else case.operation.definition.raw.address
        return urlunsplit((parts.scheme, parts.netloc, case.path, urlsplit(address or "").query, ""))

    @override
    def build_url_template(self, case: Case, base_url: str) -> str:
        return self.build_request_url(case, base_url)

    @override
    def operation_label_for_display(self, operation_label: str | None) -> str | None:
        return operation_label

    @property
    def credential_options(self) -> str:
        return "`--auth`, `-H` or `[auth.ws_security]` in `schemathesis.toml`"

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
        usage = FilterUsage(self.filter_set)
        for label, operation in self.operations.items():
            statistic.operations.total += 1
            api_operation = self._build_operation(label, operation)
            if not self._should_skip(api_operation):
                statistic.operations.selected += 1
            usage.record(OperationContext(operation=api_operation))
        statistic.unmatched_filters = usage.unmatched_filters()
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
            schema = self._request_schema(label)
            if isinstance(schema, UnsupportedMessage):
                yield Err(_unsupported_message_error(label, schema))
            else:
                yield Ok(api_operation)

    @override
    def iter_schema_warnings(self) -> list[SchemaWarning]:
        warnings: list[SchemaWarning] = []
        for result in self.get_all_operations():
            if isinstance(result, Ok):
                label = result.ok().label
                warnings.extend(
                    UnsupportedFieldWarning(operation_label=label, field=member, reason=f"{reason} is not supported")
                    for member, reason in self._supported_schema(label).omitted.items()
                )
        return warnings

    def _request_schema(self, label: str) -> RequestSchema | UnsupportedMessage:
        """Schema of the request body values of an operation, or why there is none."""
        if label not in self._request_schemas:
            try:
                self._request_schemas[label] = request_schema(self.operations[label])
            except UnsupportedMessage as exc:
                # The traceback would keep everything the conversion created.
                self._request_schemas[label] = exc.with_traceback(None)
        return self._request_schemas[label]

    def _supported_schema(self, label: str) -> RequestSchema:
        schema = self._request_schema(label)
        if isinstance(schema, UnsupportedMessage):
            raise _unsupported_message_error(label, schema)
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
        if isinstance(case.body, (NotSet, bytes)):
            return case.body
        return self._write_envelope(case)

    def _write_envelope(self, case: Case, login: str = "") -> bytes:
        label = case.operation.label
        # Reading `Case.meta` would revalidate the case. A body made to break the message can lose its violation
        # to a hook or a link and still have values the message has no place for.
        is_strict = case._meta is None or not case._meta.phase.data.mutations
        self._supported_schema(label)
        try:
            return write_envelope(
                self.operations[label],
                case.body,
                login,
                is_strict=is_strict,
                text_form=case._meta.text_form if case._meta is not None else None,
            )
        except InvalidValue as exc:
            raise SerializationError(f"Cannot write the request body of `{label}`: {exc}") from None

    def _describe_violations(self, label: str, body: Body) -> str | None:
        """How the XML of a request body breaks the WSDL, or `None` if it does not."""
        if isinstance(body, NotSet):
            return None
        # A hook may have serialized the message already.
        content = body if isinstance(body, bytes) else write_envelope(self.operations[label], body, is_strict=False)
        message = read_envelope(content)
        if isinstance(message, MalformedEnvelope):
            return None
        return describe_violations(self.operations[label], message)

    @override
    def revalidate_case_metadata(self, case: Case) -> None:
        meta = case._meta
        assert meta is not None
        if ParameterLocation.BODY in meta._dirty and meta.generation.mode.is_negative:
            description = self._describe_violations(case.operation.label, case.body)
            if description is None:
                meta.generation.mode = GenerationMode.POSITIVE
                meta.components = dict.fromkeys(meta.components, ComponentInfo(mode=GenerationMode.POSITIVE))
            else:
                meta.phase.data.description = description
            meta.update_validated_hash(ParameterLocation.BODY, case._hash_container(case.body))
        super().revalidate_case_metadata(case)

    @override
    def response_end_detector(self, operation: APIOperation) -> Callable[[bytearray, bool], bool]:
        return partial(self._is_response_complete, operation.label)

    def _is_response_complete(self, label: str, content: bytearray, is_silent: bool) -> bool:
        # Stopping early costs the connection, so only operations that left a response open before do it.
        if not is_silent and label not in self._left_open:
            return False
        if isinstance(read_envelope(bytes(content)), MalformedEnvelope):
            return False
        self._left_open.add(label)
        return True

    @override
    def body_with_credentials(self, case: Case) -> bytes | None:
        login = self.config.ws_security_for(operation=case.operation)
        if login is None or isinstance(case.body, (NotSet, bytes)):
            return None
        headers = case.body.get(HEADERS_KEY) if isinstance(case.body, Mapping) else None
        # Generated headers have no login, so this one is set by the user.
        if isinstance(headers, Mapping) and _security_header(self.operations[case.operation.label]) in headers:
            return None
        return self._write_envelope(case, write_login(login))

    @override
    def transport_kwargs_without_credentials(
        self, operation: APIOperation, kwargs: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        return {**super().transport_kwargs_without_credentials(operation, kwargs), "auth": None}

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
        # A WSDL declares neither cookies nor a query, so only hooks set them.
        parameters: dict[ContainerName, dict[str, Any] | None] = {"headers": headers, "cookies": None, "query": None}
        if generation_mode.is_negative:
            negated = self._invalid_bodies(operation, body, generation)
            # With nothing to negate, a step sends a valid request, as others need values from its response.
            if negated is not None or phase is not TestPhase.STATEFUL:
                return negative_cases(
                    operation=operation,
                    bodies=negated,
                    describe=partial(self._describe_violations, operation.label),
                    parameters=parameters,
                    hooks=hooks,
                    auth_storage=auth_storage,
                    generation=generation,
                    phase=phase,
                )
        bodies: SearchStrategy[Body]
        if isinstance(body, (NotSet, LinkedValues)):
            schema = with_fixed_values(self._supported_schema(operation.label), configured_body_values(operation))
            if schema.schema is None:
                # An empty value makes the transport send the envelope.
                bodies = st.just({})
            else:
                bodies = _message_values(schema.schema, generation)
            headers_schema = self._generated_headers(operation, schema)
            if headers_schema is not None and bodies is not EMPTY_STRATEGY:
                bodies = st.builds(add_headers, bodies, _message_values(headers_schema, generation))
            if isinstance(body, LinkedValues):
                bodies = bodies.map(partial(with_values, values=body.values))
        else:
            bodies = st.just(body)
        cases = body_cases(
            operation=operation,
            bodies=bodies,
            parameters=parameters,
            hooks=hooks,
            auth_storage=auth_storage,
            phase=phase,
            skip=False,
        )
        return st.builds(_with_text_form, cases, text_forms())

    def _generated_headers(self, operation: APIOperation, schema: RequestSchema) -> JsonSchemaObject | None:
        """Schema of the SOAP headers that get generated values."""
        headers = schema.headers
        if headers is not None and self.config.ws_security_for(operation=operation) is not None:
            security = _security_header(self.operations[operation.label])
            # Random values would replace the configured login. Only a fixed value makes a header required.
            if security not in headers["required"]:
                return _without_property(headers, security)
        return headers

    def _invalid_bodies(
        self, operation: APIOperation, body: Body | LinkedValues, generation: GenerationConfig
    ) -> SearchStrategy[GeneratedValue] | None:
        """Request bodies that break the types of the message, or `None` if there is nothing to break."""
        label = operation.label
        configured = list(configured_body_values(operation))
        schema = with_fixed_values(self._supported_schema(label), configured)
        message = self.operations[label].input
        assert message is not None
        is_encoded = message.use == "encoded"
        fixed = fixed_body_values(schema, configured)
        fixed_paths = [split_body_path(path) for path in fixed]
        # Only the values of the parts can break an encoded message, and a fixed value replaces a broken one.
        is_breakable = not is_encoded or any(
            part.type is not None and part.type.name != ANY_TYPE and [part.name] not in fixed_paths
            for part in message.parts
        )
        if schema.schema is None or not is_breakable or not isinstance(body, (NotSet, LinkedValues)):
            return None
        characters = _alphabet(generation)
        key = (label, characters, generation.allow_extra_parameters)
        if key not in self._invalid_values:
            breakable = allow_values_written_as_text(schema.schema) if is_encoded else schema.schema
            values = invalid_bodies(breakable, label, characters, generation)
            if is_encoded:
                # Many values are valid in the SOAP encoding. A filter draws again before it discards the test case.
                values = values.filter(lambda generated: self._describe_violations(label, generated.value) is not None)
            self._invalid_values[key] = values
        bodies = self._invalid_values[key]
        if fixed:
            bodies = build_body_override_overlay_strategy(bodies, overrides=fixed, validator=None)
        headers = self._generated_headers(operation, schema)
        if headers is not None:
            bodies = st.builds(
                lambda generated, headers: generated.map_value(partial(add_headers, headers=headers)),
                bodies,
                _message_values(headers, generation),
            )
        if isinstance(body, LinkedValues):
            fill = partial(with_values, values=body.values)
            bodies = bodies.map(lambda generated: generated.map_value(fill))
        return bodies

    @override
    def describe_unsatisfiable_operation(self, operation: APIOperation) -> str | None:
        schema = self._supported_schema(operation.label).schema
        generation = self.config.generation_for(operation=operation)
        is_unsatisfiable = schema is not None and _message_values(schema, generation) is EMPTY_STRATEGY
        reason = "No value satisfies the schema of its request message"
        return f"Cannot generate test data for `{operation.label}`\n\n{reason}" if is_unsatisfiable else None

    def _read_fault(self, response: Response) -> Fault | None:
        fault = read_fault(response)
        if fault is None:
            return None
        # Some toolkits add the only fault an operation declares, empty, to every unexpected error.
        return replace(fault, detail=[item for item in fault.detail if not self._is_empty_only_fault(item)])

    def _is_empty_only_fault(self, element: Element) -> bool:
        declaration = self._only_faults.get(element.tag)
        if declaration is None or len(element) or element.attrib or (element.text or "").strip():
            return False
        # The name alone is the whole fault when its type has no content.
        return not declaration.type.is_empty()

    def _fault_kind(self, response: Response) -> FaultKind | None:
        fault = self._read_fault(response)
        if fault is None:
            return None
        # Some toolkits send every fault an operation declares with the code for server errors.
        if fault.kind is FaultKind.SERVER_ERROR and any(item.tag in self._declared_faults for item in fault.detail):
            return FaultKind.UNKNOWN
        return fault.kind

    @override
    def default_call_outcome(self, case: Case, response: Response) -> CallOutcome:
        kind = self._error_kind(response)
        if kind is None:
            return super().default_call_outcome(case, response)
        return CallOutcome.REJECTED if kind is FaultKind.REJECTION else CallOutcome.UNINFORMATIVE

    @override
    def response_status_code(self, response: Response) -> int:
        kind = self._error_kind(response)
        if kind is FaultKind.SERVER_ERROR:
            return SERVER_ERROR_STATUS
        if kind in _FAULT_STATUSES and response.status_code not in ACCESS_STATUSES:
            return _FAULT_STATUSES[kind]
        return response.status_code

    @override
    def is_request_handled(self, response: Response) -> bool:
        # Services report their own problems, like an unknown order, with the status of server errors.
        is_own_fault = self._error_kind(response) is FaultKind.UNKNOWN and response.status_code not in ACCESS_STATUSES
        return is_own_fault or super().is_request_handled(response)

    @override
    def is_response_status_expected(self, response: Response, expected_statuses: list[str]) -> bool:
        is_expected = super().is_response_status_expected(response, expected_statuses)
        kind = self._error_kind(response)
        if kind is None:
            return is_expected
        if kind is not FaultKind.SERVER_ERROR:
            return True
        # An expected successful status does not make the fault in the response expected.
        return SERVER_ERROR_STATUS in expand_status_codes(expected_statuses) or (
            is_expected and response.status_code >= 500
        )

    @override
    def evaluate_server_error(self, ctx: CheckContext, response: Response, case: Case) -> None:
        if not is_read_by_checks(response) or self._error_kind(response) is FaultKind.UNKNOWN:
            ctx.internals.inconclusive = Inconclusive.NOT_DOCUMENTED

    @override
    def is_served(self, case: Case, response: Response) -> bool:
        message = read_message(response)
        return not (isinstance(message, MalformedEnvelope) and is_sent_before_service(message, response))

    def _find_database_error(self, response: Response) -> DatabaseError | None:
        """The database error in a response that does not say that the service failed."""
        kind = self._fault_kind(response)
        if kind is FaultKind.SERVER_ERROR or (kind is None and response.status_code >= 500):
            return None
        return find_database_error(response)

    def _error_kind(self, response: Response) -> FaultKind | None:
        """Who is responsible for the error in a response; `None` if it reports no error."""
        if self._find_database_error(response) is not None:
            return FaultKind.SERVER_ERROR
        return self._fault_kind(response)

    @override
    def server_error(self, case: Case, response: Response) -> ServerError:
        failure = self._read_server_error(case, response)
        meta, sent = case.meta, response.request.body
        if meta is not None and meta.generation.mode.is_negative and isinstance(sent, bytes):
            # The caller can replace the generated body, so only the sent one counts.
            violations = self._describe_violations(case.operation.label, sent)
            if violations is not None:
                note = f"The request does not match the WSDL:\n\n{violations}"
                failure.message = f"{failure.message}\n\n{note}" if failure.message else note
        return failure

    def _read_server_error(self, case: Case, response: Response) -> ServerError:
        error = self._find_database_error(response)
        if error is not None:
            return ServerError(
                operation=case.operation.label,
                status_code=response.status_code,
                message=f"Database error in the response: {error.message}",
                origin=error.origin,
            )
        fault = self._read_fault(response)
        if fault is None:
            return super().server_error(case, response)
        return ServerError(
            operation=case.operation.label,
            status_code=response.status_code,
            message=f"SOAP fault `{fault.code}`: {fault.reason}",
            origin=fault.origin(sent_values(response), self._values_listed_for(case.operation.label)),
        )

    def _read_refusal(self, case: Case, response: Response) -> _Refusal | None:
        """How the service refused the message; `None` if it did not, or the reason is not the message."""
        fault = self._read_fault(response)
        if fault is not None and self._error_kind(response) in (FaultKind.REJECTION, FaultKind.UNKNOWN):
            return _Refusal(
                message=f"SOAP fault `{fault.code}`: {fault.reason}",
                origin=fault.origin(sent_values(response), self._values_listed_for(case.operation.label)),
            )
        if self.classify_call_outcome(case, response) is CallOutcome.REJECTED:
            status = f"HTTP status {response.status_code}"
            return _Refusal(message=status, origin=status)
        return None

    def _values_listed_for(self, label: str) -> set[str]:
        if label not in self._listed_values:
            schema = self._request_schema(label)
            schemas = [] if isinstance(schema, UnsupportedMessage) else [schema.schema, schema.headers]
            self._listed_values[label] = set(_enumerated(schemas))
        return self._listed_values[label]

    @override
    def evaluate_negative_data(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        meta = case.meta
        expected_statuses = ctx.config.negative_data_rejection.expected_statuses
        if meta is None or meta.generation.mode.is_positive or replaces_body(ctx.internals.transport_kwargs or {}):
            return None
        if isinstance(read_message(response), MalformedEnvelope):
            # Only an envelope tells that the service processed the request.
            ctx.internals.inconclusive = Inconclusive.NOT_DOCUMENTED
            return None
        if self.is_response_status_expected(response, expected_statuses):
            return None
        raise AcceptedNegativeData(
            operation=case.operation.label,
            message=f"The service accepted a request that does not match the WSDL:\n\n{meta.phase.data.description}",
            status_code=response.status_code,
            expected_statuses=expected_statuses,
        )

    @override
    def evaluate_positive_data(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        meta = case.meta
        if meta is None or meta.text_form is None:
            ctx.internals.inconclusive = Inconclusive.REQUEST
            return None
        if self.classify_call_outcome(case, response) is CallOutcome.ACCEPTED:
            return None
        ctx.internals.inconclusive = Inconclusive.COMPARISON
        refusal = self._read_refusal(case, response)
        if refusal is None:
            return None
        usual = _send_in_form(ctx, case, None)
        if self.classify_call_outcome(case, usual) is not CallOutcome.ACCEPTED:
            return None
        # The first message could be refused for a reason that is gone by now.
        repeated = self._read_refusal(case, _send_in_form(ctx, case, meta.text_form))
        if repeated is None or repeated.origin != refusal.origin:
            return None
        raise RejectedPositiveData(
            operation=case.operation.label,
            message=f"The service refused a message with {FORM_DESCRIPTIONS[meta.text_form]}, "
            f"but accepted the same message in its usual form:\n\n{refusal.message}",
            status_code=response.status_code,
            allowed_statuses=ctx.config.positive_data_acceptance.expected_statuses,
        )

    @override
    def evaluate_auth(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        return check_credentials_are_required(ctx, response, case)

    @override
    def validate_response(self, operation: APIOperation, response: Response, *, case: Case | None = None) -> bool:
        raw: Operation = operation.definition.raw
        message = validate_envelope(operation.label, raw, response)
        if message is None:
            return is_read_by_checks(response)
        validate_message(operation.label, raw, message)
        return message.fault is None or has_declared_detail(raw, message.fault)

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

    @cached_property
    def links(self) -> list[BodyLink]:
        """Links between the operations that filters leave."""
        return self.links_between(result.ok().label for result in self.get_all_operations() if isinstance(result, Ok))

    def links_between(self, labels: Iterable[str]) -> list[BodyLink]:
        """Links between the given operations, without those whose requests cannot be generated."""
        requests = {label: self._request_schema(label) for label in labels}
        supported = {label: request for label, request in requests.items() if isinstance(request, RequestSchema)}
        return infer_links({label: self.operations[label] for label in supported}, supported)

    @cached_property
    def _links_by_source(self) -> dict[str, list[BodyLink]]:
        links: dict[str, list[BodyLink]] = {}
        for link in self.links:
            links.setdefault(link.source, []).append(link)
        return links

    @override
    def as_state_machine(self) -> type[APIStateMachine]:
        return create_state_machine(self)

    @override
    def build_state_machine(
        self, *, feedback: FeedbackSources, link_calibration: LinkCalibrationState | None
    ) -> type[APIStateMachine]:
        return create_state_machine(self, feedback)

    @override
    def apply_stateful_inference(self, observations: Observations | None) -> StatefulInference:
        operations = {result.ok().label: result.ok() for result in self.get_all_operations() if isinstance(result, Ok)}
        count = len(usable_links(operations, self.links, allows_negative=True))
        return StatefulInference(inferred=count, total=count, selected=count)

    @override
    def iter_link_candidates(
        self,
        *,
        operation: APIOperation,
        case: Case,
        response: Response,
        operations_by_label: dict[str, APIOperation],
        excluded_labels: set[str],
    ) -> list[LinkCandidate]:
        candidates = []
        source, types = self.operations[operation.label], self._types_in_response(operation.label)
        for link in self._links_by_source.get(operation.label, []):
            if link.target not in operations_by_label or link.target in excluded_labels:
                continue
            for linked in linked_items(source, response, link.fields, types):
                body = LinkedValues({name: field.value for name, field in linked.items()})
                target = operations_by_label[link.target]
                candidates.append(link_candidate(link, target, parent=case, body=body, linked=linked))
        return candidates

    def _types_in_response(self, label: str) -> dict[str, XsdType | XsdAttribute]:
        if label not in self._response_types:
            self._response_types[label] = response_types(self.operations[label])
        return self._response_types[label]

    @override
    def linked_items(self, fields: Mapping[str, str], output: StepOutput) -> list[dict[str, LinkedField]]:
        label = output.case.operation.label
        return linked_items(self.operations[label], output.response, fields, self._types_in_response(label))

    @override
    def resolve_link_value(
        self, location: ParameterLocation, definition: object, output: StepOutput, recorded: object
    ) -> object:
        assert isinstance(definition, str)
        label = output.case.operation.label
        value = response_value(self.operations[label], output.response, definition, self._types_in_response(label))
        return UNRESOLVABLE if value is None else value

    @override
    def read_link_value(
        self, case: Case, location: ParameterLocation, name: str, definition: object, parent_body: str
    ) -> object:
        return value_in_request(case.body, name)

    @override
    def write_link_value(
        self, case: Case, location: ParameterLocation, name: str, recorded: object, value: object
    ) -> None:
        assert isinstance(value, (str, int, dict))
        case.body = with_values(case.body, {name: value})


def _security_header(operation: Operation) -> str | None:
    """Key of the WS-Security header among the declared headers of a request."""
    message = operation.input
    assert message is not None
    members = members_of(read_headers(message.headers))
    return next((member.key for member in members if member.element.name == SECURITY_HEADER), None)


def _without_property(schema: JsonSchemaObject, name: str | None) -> JsonSchemaObject:
    return {**schema, "properties": {key: value for key, value in schema["properties"].items() if key != name}}


def _enumerated(node: object) -> Iterator[str]:
    """Values of all enumerations in a schema."""
    if isinstance(node, dict):
        # A property can have this name.
        if isinstance(node.get("enum"), list):
            yield from node["enum"]
        for child in node.values():
            yield from _enumerated(child)
    elif isinstance(node, list):
        for child in node:
            yield from _enumerated(child)


def _message_values(schema: JsonSchema, generation: GenerationConfig) -> SearchStrategy[JsonValue]:
    return message_values(schema, _alphabet(generation))


def _send_in_form(ctx: CheckContext, case: Case, form: str | None) -> Response:
    """Send the message of `case` again, with its text written in the given form."""
    copy = _with_text_form(case.derive(keep_auth=True), form)
    response = ctx.internals.send_copy(case, copy, dict(ctx.internals.transport_kwargs or {}))
    label = "usual form" if form is None else "same form again"
    ctx.internals.sent.append(SentRequest(case=copy, response=response, label=label))
    return response


def _with_text_form(case: Case, form: str | None) -> Case:
    assert case._meta is not None
    case._meta.text_form = form
    return case


def _alphabet(generation: GenerationConfig) -> Alphabet:
    return alphabet(allow_x00=generation.allow_x00, codec=generation.codec)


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


def _unsupported_message_error(label: str, exc: UnsupportedMessage) -> InvalidSchema:
    if isinstance(exc, UndeclaredMessage):
        return InvalidSchema(f"The WSDL does not describe the request of `{label}`: {exc.reason}", path=label)
    return InvalidSchema(f"Schemathesis cannot generate requests for `{label}`: unsupported {exc.reason}", path=label)


if TYPE_CHECKING:
    # mypy fails here when the schema drifts from the `ApiSchema` protocol
    def _verify_api_schema_protocol(schema: SoapSchema) -> ApiSchema:
        return schema
