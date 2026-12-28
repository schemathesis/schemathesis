from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import urljoin, urlsplit

import jsonschema_rs
from packaging import version
from requests.structures import CaseInsensitiveDict
from typing_extensions import override

from schemathesis.config import (
    ApiKeyAuthConfig,
    DynamicTokenAuthConfig,
    HttpBasicAuthConfig,
    HttpBearerAuthConfig,
)
from schemathesis.core import NOT_SET, Body, NotSet, Specification, media_types
from schemathesis.core.errors import (
    IncorrectUsage,
    InvalidSchema,
    InvalidStateMachine,
    OperationNotFound,
    RefResolutionError,
    not_found_message,
)
from schemathesis.core.jsonschema import Bundler
from schemathesis.core.jsonschema.bundler import BundleCache
from schemathesis.core.jsonschema.resolver import (
    IN_MEMORY_BASE_URI,
    Resolver,
    is_remote_uri,
    make_root_resolver,
    resolve_reference_uri,
)
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.result import Ok, Result
from schemathesis.core.statistic import ApiStatistic, StatefulInference
from schemathesis.core.transforms import jsonify_python_specific_types
from schemathesis.core.transport import (
    LOWERCASE_HTTP_METHODS,
    LowercaseHttpMethod,
    Response,
    never_has_body,
    response_content_type,
    restful_method_priority,
)
from schemathesis.engine.link_calibration import LinkCalibrationState
from schemathesis.generation import overrides
from schemathesis.generation.case import Case
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.meta import (
    MEDIA_TYPE_PROBES,
    CaseMetadata,
    ComponentInfo,
    CoverageScenario,
    TestPhase,
    coverage_scenario,
)
from schemathesis.resources import ExtraDataSource, ResourcePool
from schemathesis.specs.openapi import adapter
from schemathesis.specs.openapi._auth_retry import (
    build_retry_transport_kwargs,
    declares_authorization_header,
    get_security_parameters,
    remove_auth,
)
from schemathesis.specs.openapi.adapter.parameters import RequestBodySchemaCache
from schemathesis.specs.openapi.adapter.protocol import SpecificationAdapter
from schemathesis.specs.openapi.adapter.responses import ResponseSchemaCache
from schemathesis.specs.openapi.adapter.security import OpenApiSecurity
from schemathesis.specs.openapi.analysis import OpenAPIAnalysis

from ...generation import GenerationMode
from ...hooks import (
    HookContext,
    HookDispatcher,
    dispatch_before_process_path,
)
from ...schemas import APIOperation, APIOperationMap, BaseSchema
from . import checks, expressions
from ._hypothesis import openapi_cases
from ._operation_lookup import OperationLookup
from .examples import get_strategies_from_examples
from .operations import (
    SCHEMA_PARSING_ERRORS,
    OperationLoader,
    RawSchemaVersion,
    iter_path_item_operations,
    resolve_path_item,
)
from .serialization import _build_urlencoded_serializer
from .stateful import (
    LinkedBody,
    collect_transitions,
    create_state_machine,
    label_invalid_link_values,
    linked_cases,
)
from .utils import PathTemplate, compile_path_template, parse_spec_version, read_from_wire, with_declared_header_names
from .validation import documents_checked_part, validate_documented_response

if TYPE_CHECKING:
    from typing import Self, TypeAlias

    from hypothesis import HealthCheck
    from hypothesis.strategies import SearchStrategy

    from schemathesis.auths import AuthContext, AuthProvider, AuthStorage
    from schemathesis.checks import CheckContext
    from schemathesis.config import GenerationConfig
    from schemathesis.core.cache import CacheWriter
    from schemathesis.core.error_feedback import ErrorFeedbackStore
    from schemathesis.core.error_feedback.store import Observation
    from schemathesis.core.jsonschema.types import JsonValue
    from schemathesis.core.schema_analysis import SchemaWarning
    from schemathesis.core.spec import ApiSchema
    from schemathesis.engine.observations import Observations
    from schemathesis.engine.recorder import RecordedScenario, ScenarioRecorder
    from schemathesis.filters import FilterSet
    from schemathesis.generation.coverage import GenerationSession
    from schemathesis.generation.dictionaries import PairedDictionaries
    from schemathesis.generation.hypothesis.reporting import UnhealthyParameter
    from schemathesis.generation.stateful import APIStateMachine
    from schemathesis.generation.stateful.state_machine import LinkCandidate, StepInput, StepOutput
    from schemathesis.specs.openapi.adapter import OpenApiResponses
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter
    from schemathesis.specs.openapi.adapter.security import OpenApiSecurityParameters, SecurityRequirements
    from schemathesis.specs.openapi.auth_flow.bootstrap import OpenApiAuthFlow
    from schemathesis.specs.openapi.types import OperationObject

    OpenApiOperation: TypeAlias = APIOperation[
        OpenApiParameter, OpenApiResponses, OpenApiSecurityParameters, "OpenApiSchema"
    ]
    OpenApiCase: TypeAlias = Case[OpenApiOperation]

_V3_1 = version.parse("3.1")
_V3_2 = version.parse("3.2")


def _validation_value(meta: CaseMetadata, location: ParameterLocation, value: object, current_hash: int) -> object:
    raw = meta.raw_containers.get(location)
    # An unchanged container validates as its typed snapshot, since coverage stringifies query and path values.
    if current_hash == meta._initial_hashes.get(location) and raw is not None:
        return raw
    if isinstance(value, Mapping) and isinstance(raw, Mapping):
        # Keys still in generated wire form validate as typed; keys set by hooks, auth or overrides validate as sent.
        original = meta._initial_containers.get(location, {})
        return {
            key: raw[key] if key in raw and key in original and original[key] == current else current
            for key, current in value.items()
        }
    return value


@dataclass(eq=False, repr=False)
class OpenApiSchema(BaseSchema):
    adapter: SpecificationAdapter = None  # type: ignore[assignment]
    _spec_version: str = field(init=False)

    @override
    def clone(self, *, test_function: Callable | NotSet = NOT_SET, filter_set: FilterSet | NotSet = NOT_SET) -> Self:
        cloned = super().clone(test_function=test_function, filter_set=filter_set)
        # Clones share the raw schema, so a change made through one makes every clone's operations stale.
        cloned.raw_schema_version = self.raw_schema_version
        cloned._operations = OperationLoader(cloned)
        return cloned

    @override
    def __post_init__(self) -> None:
        self._initialize_adapter()
        super().__post_init__()
        self.analysis = OpenAPIAnalysis(self)
        self._bundler = Bundler(ref_siblings_apply=self.adapter.ref_siblings_apply)
        self._bundle_cache: BundleCache = {}
        self.response_schema_cache = ResponseSchemaCache()
        self.request_body_schema_cache = RequestBodySchemaCache()
        self.raw_schema_version = RawSchemaVersion()
        self._operation_lookup = OperationLookup(self)
        self._operations = OperationLoader(self)
        # Path-level dedup of undeclared-method coverage probes for callers that pass no run-scoped session.
        self.coverage_unexpected_methods_seen: set[tuple[str, str]] = set()
        # Security requirements found by runtime auth inference, per operation; the parsed spec stays unchanged.
        self._inferred_security: dict[str, SecurityRequirements] = {}
        # Dictionaries whose values belong together, per operation label; built from dictionaries already loaded.
        self.dictionary_pairs: dict[str, list[PairedDictionaries]] = {}
        # Credentials from automatic sign-up, keyed by security scheme.
        self.bootstrapped_auth: dict[str, DynamicTokenAuthConfig] = {}
        # Credentials of the signed-up account, keyed by the login operation label.
        self.bootstrapped_credentials: dict[str, dict[str, JsonValue]] = {}

    def _initialize_adapter(self) -> None:
        swagger_version = self.raw_schema.get("swagger")
        if swagger_version is not None:
            # Swagger has a single version, so an unquoted YAML `2.0` is unambiguous.
            self._spec_version = str(swagger_version or "2.0")
            self.adapter = adapter.v2
            return

        openapi_version = self.raw_schema.get("openapi")
        if openapi_version is not None:
            self._spec_version = openapi_version
            parsed_version = parse_spec_version(openapi_version)
            if parsed_version >= _V3_2:
                self.adapter = adapter.v3_2
            elif parsed_version >= _V3_1:
                self.adapter = adapter.v3_1
            else:
                self.adapter = adapter.v3_0
            return

        raise InvalidSchema("Unable to determine Open API version for this schema.")

    @override
    @cached_property
    def specification(self) -> Specification:
        return Specification.openapi(version=self._spec_version)

    @property
    @override
    def title(self) -> str | None:
        info = self.raw_schema.get("info")
        title = info.get("title") if isinstance(info, dict) else None
        return title if isinstance(title, str) else None

    @cached_property
    def security(self) -> OpenApiSecurity:
        return OpenApiSecurity(raw_schema=self.raw_schema, adapter=self.adapter, resolver=self.root_resolver)

    @override
    def describe_unsatisfiable_operation(self, operation: APIOperation) -> str | None:
        from schemathesis.specs.openapi.diagnostics import find_unsatisfiable_parameter

        unsatisfiable = find_unsatisfiable_parameter(operation)
        return None if unsatisfiable is None else unsatisfiable.get_error_message(self.config.output)

    @override
    def find_unhealthy_parameter(self, operation: APIOperation, reason: HealthCheck) -> UnhealthyParameter | None:
        from schemathesis.specs.openapi.diagnostics import find_unhealthy_parameter

        return find_unhealthy_parameter(operation, reason)

    @override
    def auth_flow(self) -> OpenApiAuthFlow | None:
        spec = self.analysis.auth_flow
        if spec is None:
            return None
        from schemathesis.specs.openapi.auth_flow.bootstrap import OpenApiAuthFlow

        return OpenApiAuthFlow(schema=self, spec=spec)

    @override
    def is_security_param_negated(self, case: Case) -> bool:
        return self.security.is_security_param_negated(case)

    @override
    def alternative_credentials(
        self, operation: APIOperation, *, include_required: bool = False
    ) -> list[tuple[ParameterLocation, str]]:
        from schemathesis.specs.openapi.adapter.security import ORIGINAL_SECURITY_TYPE_KEY

        return [
            (parameter.location, parameter.name)
            for parameter in operation.iter_parameters()
            if (include_required or not parameter.is_required) and ORIGINAL_SECURITY_TYPE_KEY in parameter.definition
        ]

    @override
    def login_cookies(self, operation: APIOperation) -> list[str]:
        return [
            parameter.name
            for parameter in operation.security.iter_parameters()
            if parameter.location == ParameterLocation.COOKIE
        ]

    @override
    def unused_credentials(
        self, operation: APIOperation, headers: Mapping[str, Any], cookies: Mapping[str, Any]
    ) -> list[tuple[ParameterLocation, str]]:
        return self.security.unused_credentials(operation, headers, cookies, self.alternative_credentials(operation))

    @override
    def security_auth_providers(self) -> Iterator[AuthProvider]:
        return iter(self.security._auth_provider_cache.values())

    @override
    def without_credentials(self, case: Case) -> Case:
        return remove_auth(super().without_credentials(case), get_security_parameters(case.operation))

    @override
    def transport_kwargs_without_credentials(
        self, operation: APIOperation, kwargs: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        parameters = get_security_parameters(operation)
        stripped = build_retry_transport_kwargs(
            super().transport_kwargs_without_credentials(operation, kwargs), parameters
        )
        # If the API does not declare it, the login in the URL or netrc may be for a proxy in front of the API.
        if declares_authorization_header(parameters):
            stripped["auth"] = None
        return stripped

    @property
    def auth_schemes(
        self,
    ) -> dict[str, ApiKeyAuthConfig | HttpBasicAuthConfig | HttpBearerAuthConfig | DynamicTokenAuthConfig]:
        """Credentials per security scheme: configured ones, plus a token from automatic sign-up."""
        return {**self.config.auth.all_openapi_schemes, **self.bootstrapped_auth}

    @override
    def apply_auth(self, case: Case, context: AuthContext) -> bool:
        """Apply OpenAPI-aware authentication to `case`; returns whether any was applied."""
        all_schemes = self.auth_schemes
        if not all_schemes:
            return False
        return self.security.apply_auth(case, context, all_schemes)

    @override
    def create_extra_data_source(self) -> ExtraDataSource | None:
        return self.analysis.extra_data_source

    @override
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
        from schemathesis.specs.openapi.auth_inference import record_auth_inference

        record_auth_inference(
            store=store,
            recorder=recorder,
            case=case,
            response=response,
            transport_kwargs=transport_kwargs,
            cache_writer=cache_writer,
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
        from schemathesis.specs.openapi.coverage._operation import iter_coverage_cases, reject_unsupported_values

        phases_config = self.config.phases_for(operation=operation)
        cases = iter_coverage_cases(
            operation=operation,
            generation_modes=generation_modes,
            generate_duplicate_query_parameters=phases_config.coverage.generate_duplicate_query_parameters,
            unexpected_methods=phases_config.coverage.unexpected_methods,
            generation_config=generation_config,
            extra_data_source=extra_data_source,
            unexpected_methods_seen=session.unexpected_methods_seen
            if session is not None
            else self.coverage_unexpected_methods_seen,
            error_feedback=error_feedback,
            session=session,
            # Configured objects still unserialized here spread into one key per property when sent.
            overridden=frozenset(
                (location, name)
                for location, container in overrides.for_operation(self.config, operation=operation).items()
                for name, value in container.items()
                if isinstance(value, dict)
            ),
        )
        return reject_unsupported_values(operation, cases)

    @override
    def revalidate_case_metadata(self, case: Case) -> None:
        meta = case._meta
        assert meta is not None
        validator_cls = self.adapter.jsonschema_validator_cls
        for location in list(meta._dirty):
            value = case.get_container(location)
            current_hash = case._hash_container(value)
            if case._replaceable_credentials and isinstance(value, Mapping):
                # Generated credentials that were left out do not make the case invalid.
                original = meta._initial_containers.get(location, {})
                credentials = case._replaceable_credentials
                left_out = {name: item for name, item in original.items() if (location, name, None) in credentials}
                value = {**left_out, **value}
            if location == ParameterLocation.HEADER and isinstance(value, Mapping):
                # Undeclared headers like auth never make the input invalid.
                named = with_declared_header_names(value, case.operation)
                value = {name: item for name, item in named.items() if name in case.operation.headers}
            validation_value = _validation_value(meta, location, value, current_hash)
            is_valid: bool | None
            if location == ParameterLocation.HEADER and coverage_scenario(case) in MEDIA_TYPE_PROBES:
                # Headers cannot validate a Content-Type probe, which is negative through its media type.
                is_valid = None
            elif location == ParameterLocation.HEADER and case._left_out_header is not None:
                # Auth or config may give the header a value, but the request is sent without it.
                is_valid = False
            else:
                try:
                    is_valid = case._is_valid_component(location, validation_value, validator_cls)
                    if not is_valid and location != ParameterLocation.BODY and isinstance(validation_value, Mapping):
                        # Parameters are sent as text, so `"5"` for an integer parameter reaches the server as `5`.
                        is_valid = case._is_valid_component(
                            location, read_from_wire(case.operation, location, validation_value), validator_cls
                        )
                except jsonschema_rs.ValidationError:
                    # A schema invalid under its own draft cannot validate the value, so the generation-time mode stays.
                    is_valid = None
            if location in meta.components and is_valid is not None:
                new_mode = GenerationMode.POSITIVE if is_valid else GenerationMode.NEGATIVE
                meta.components[location] = ComponentInfo(mode=new_mode)
            meta.update_validated_hash(location, current_hash)
            meta.clear_dirty(location)
        # The undeclared method is the violation itself, so no container edit makes the request valid.
        if meta.components and coverage_scenario(case) != CoverageScenario.UNSPECIFIED_HTTP_METHOD:
            if all(info.mode.is_positive for info in meta.components.values()):
                meta.generation.mode = GenerationMode.POSITIVE
            else:
                meta.generation.mode = GenerationMode.NEGATIVE

    @override
    def operations_with_incoming_links(self) -> set[str]:
        operations = [result.ok() for result in self.get_all_operations() if isinstance(result, Ok)]
        try:
            transitions = collect_transitions(operations)
        except InvalidStateMachine:
            return set()
        return {label for label, entry in transitions.operations.items() if entry.incoming}

    @override
    def resource_producers(self) -> dict[str, set[str]]:
        # From the inferred graph, so it reports what was found in the schema, not what the API can do.
        operations = self.analysis.dependency_graph.operations
        by_resource: dict[str, set[str]] = {}
        for label, node in operations.items():
            for output in node.outputs:
                by_resource.setdefault(output.resource.name, set()).add(label)
        producers: dict[str, set[str]] = {}
        for label, node in operations.items():
            if not node.inputs:
                continue
            found: set[str] = set()
            for input_slot in node.inputs:
                found |= by_resource.get(input_slot.resource.name, set())
            producers[label] = found - {label}
        return producers

    @override
    def as_state_machine(self) -> type[APIStateMachine]:
        from schemathesis.python._constants.orchestrator import make_constants_value_source

        return self.build_state_machine(
            feedback=FeedbackSources(constants_value_source=make_constants_value_source(self)),
            link_calibration=None,
        )

    @override
    def build_state_machine(
        self,
        *,
        feedback: FeedbackSources,
        link_calibration: LinkCalibrationState | None,
    ) -> type[APIStateMachine]:
        if self.analysis.should_inject_links():
            _ = self._validation_error
            self.analysis.inject_links()
        return create_state_machine(self, feedback=feedback, link_calibration=link_calibration)

    @override
    def get_operation_layers(self, operations: list[APIOperation]) -> list[list[APIOperation]]:
        from schemathesis.specs.openapi._ordering import compute_operation_layers

        layers = compute_operation_layers(self, operations)
        if len(layers) == 1:
            # Stable sort: producers run before consumers, same-priority operations keep their order.
            return [sorted(operations, key=lambda op: restful_method_priority(op.method))]
        return layers

    @override
    def apply_stateful_inference(self, observations: Observations | None) -> StatefulInference:
        _ = self._validation_error
        injected = 0
        if observations is not None:
            # Links learned from one operation must not reach other operations sharing its response definition
            self.analysis.unshare_responses()
            # Operations recorded before unsharing still point at the shared definitions
            for operation, entries in observations.location_headers.items():
                injected += self.analysis.inferencer.inject_links(self[operation.path][operation.method], entries)
            for operation, body_entries in observations.body_urls.items():
                injected += self.analysis.inferencer.inject_links(self[operation.path][operation.method], body_entries)
        if self.analysis.should_inject_links():
            injected += self.analysis.inject_links()
        # Operations may share a response definition, so one injection adds several transitions; recount them.
        if injected:
            self.__dict__.pop("statistic", None)
            self._operations.clear_cache()
        transitions = self.statistic.transitions
        return StatefulInference(inferred=injected, total=transitions.total, selected=transitions.selected)

    @override
    def compute_fuzz_operation_weights(self, operations: list[APIOperation]) -> dict[str, int]:
        layers = self.analysis.dependency_layers
        if layers is None:
            return {op.label: 1 for op in operations}

        layer_0_labels = set(layers[0])
        graph = self.analysis.dependency_graph

        weights: dict[str, int] = {}
        for op in operations:
            if op.label not in layer_0_labels:
                weights[op.label] = 1
            else:
                node = graph.operations.get(op.label)
                # Path- and body-keyed outputs add no response values to the pool, so they do not weigh in scheduling.
                out_degree = (
                    sum(1 for output in node.outputs if output.path_parameter is None and output.body_field is None)
                    if node is not None
                    else 0
                )
                weights[op.label] = 2 + out_degree
        return weights

    @override
    def record_link_outcome(
        self,
        *,
        calibration: LinkCalibrationState,
        response: Response,
        observations: tuple[Observation, ...],
        step_input: StepInput,
        recorder: ScenarioRecorder,
    ) -> None:
        from schemathesis.specs.openapi.stateful.link_calibration import record_link_outcome

        record_link_outcome(calibration, response, observations, step_input, recorder)

    @override
    def resolve_link_value(
        self, location: ParameterLocation, definition: object, output: StepOutput, recorded: object
    ) -> object:
        value = expressions.evaluate_wildcard(definition, output, location=location)
        return expressions.prefer_recorded(value, recorded)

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
        from schemathesis.specs.openapi.stateful._link_candidates import collect_link_candidates

        return collect_link_candidates(
            operation=operation,
            case=case,
            response=response,
            operations_by_label=operations_by_label,
            excluded_labels=excluded_labels,
        )

    @override
    def label_link_values(self, case: Case, overrides: dict[str, Any]) -> None:
        label_invalid_link_values(case, overrides)

    @override
    def iter_schema_warnings(self) -> list[SchemaWarning]:
        return list(self.analysis.iter_warnings())

    @override
    def adapt_to_null_byte_in_header_failure(self) -> None:
        from schemathesis.specs.openapi import formats
        from schemathesis.specs.openapi.formats import (
            DEFAULT_HEADER_EXCLUDE_CHARACTERS,
            HEADER_FORMAT,
            header_values,
        )

        formats.register_string_format(
            HEADER_FORMAT, header_values(exclude_characters=DEFAULT_HEADER_EXCLUDE_CHARACTERS + "\x00")
        )

    def __repr__(self) -> str:
        info = self.raw_schema["info"]
        return f"<{self.__class__.__name__} for {info['title']} {info['version']}>"

    @override
    def __iter__(self) -> Iterator[str]:
        paths = self._get_paths()
        if paths is None:
            return iter(())
        return iter(paths)

    @cached_property
    def path_templates(self) -> list[PathTemplate]:
        """Paths with parameters, compiled to match the concrete paths they route."""
        return [compile_path_template(path) for path in self if "{" in path]

    @cached_property
    def default_media_types(self) -> list[str]:
        return self.adapter.get_default_media_types(self.raw_schema)

    @override
    def declared_base_path(self) -> str:
        return self.adapter.get_base_path(self.raw_schema, self.config.servers.variables or None)

    @cached_property
    def _schema_document_path(self) -> str | None:
        """Path the schema document was served from, if it came over HTTP."""
        if self.location is None:
            return None
        parts = urlsplit(self.location)
        # A `file://` location points at the filesystem and can never be an endpoint of the API under test.
        if parts.scheme not in ("", "http", "https"):
            return None
        # ASGI / WSGI loaders accept a path with no leading slash, while operation paths always have one.
        return urljoin("/", parts.path).rstrip("/")

    @property
    @override
    def declared_base_url(self) -> str | None:
        try:
            return self.adapter.get_base_url(self.raw_schema)
        except InvalidSchema:
            return None

    def _get_paths(self) -> Mapping[str, Any] | None:
        paths = self.raw_schema.get("paths")
        if not isinstance(paths, Mapping):
            return None
        return cast(Mapping[str, Any], paths)

    @override
    def _get_operation_map(self, key: str) -> APIOperationMap:
        paths = self._get_paths()
        if paths is None:
            raise KeyError(key)
        path_item = paths[key]
        try:
            path_resolver, path_item = resolve_path_item(self.root_resolver, path_item)
        except InvalidSchema:
            # A reference to a non-object node declares no operations.
            path_resolver, path_item = self.root_resolver, {}
        except RefResolutionError as exc:
            self._operations._raise_invalid_schema(exc, key)
        dispatch_before_process_path(self, HookContext(), key, path_item)
        if not isinstance(path_item, dict):
            # A non-object Path Item declares no operations.
            path_item = {}
        return APIOperationMap(self, MethodMap(self, path_resolver, key, CaseInsensitiveDict(path_item), path_item))

    @override
    def find_operation_by_label(self, label: str) -> APIOperation | None:
        try:
            method, path = label.split(" ", maxsplit=1)
            return self[path][method]
        # Both a missing path and a missing method on a known path raise `LookupError`.
        except (LookupError, ValueError):
            return None

    @override
    def on_missing_operation(self, item: str, exc: KeyError) -> NoReturn:
        self._on_missing_operation(item, exc, self)

    def _on_missing_operation(self, item: str, exc: KeyError | None, candidates: Iterable[str]) -> NoReturn:
        raise OperationNotFound(message=not_found_message(item, "", candidates), item=item) from exc

    @override
    def _measure_statistic(self) -> ApiStatistic:
        return self._operations.measure_statistic()

    @override
    def get_all_operations(self) -> Generator[Result[APIOperation, InvalidSchema], None, None]:
        """Yield every operation as `Ok`, or `Err` for an unresolvable Path Item `$ref` or an unparsable operation."""
        __tracebackhide__ = True
        yield from self._operations.iter_all()

    @override
    def validate(self) -> None:
        error = self._validation_error
        if error is not None:
            raise error

    @cached_property
    def _validation_error(self) -> jsonschema_rs.ValidationError | None:
        # Inferred links are written into the schema; this must run before them, as they are not the user's to fix.
        try:
            self.adapter.validate_schema(self.raw_schema)
        except jsonschema_rs.ValidationError as exc:
            return exc
        except TypeError:
            pass
        return None

    @cached_property
    def root_resolver(self) -> Resolver:
        location = self.location
        is_remote = location is not None and is_remote_uri(location)
        document_uri = self.raw_schema.get("$self")
        # Open API 3.2 `$self` is the document's own URI: references to it stay here, relative ones resolve against it
        if isinstance(document_uri, str) and parse_spec_version(self._spec_version) >= _V3_2:
            location = resolve_reference_uri(location or IN_MEMORY_BASE_URI, document_uri)
        return make_root_resolver(self.raw_schema, location=location, is_remote=is_remote)

    def get_content_types(self, operation: APIOperation, response: Response) -> list[str]:
        """Content types available for this API operation."""
        if response_content_type(response) is None and never_has_body(operation.method, response.status_code):
            return []
        return self.adapter.get_response_content_types(operation, response)

    def get_request_payload_content_types(self, operation: APIOperation) -> list[str]:
        return self.adapter.get_request_payload_content_types(operation)

    def _get_default_media_type(self, operation: APIOperation) -> str:
        # A payload without a media type would be ignored
        media_types = self.get_request_payload_content_types(operation)
        if len(media_types) == 1:
            return media_types[0]
        media_types_repr = ", ".join(media_types)
        raise IncorrectUsage(
            "Can not detect appropriate media type. "
            "You can either specify one of the defined media types "
            f"or pass any other media type available for serialization. Defined media types: {media_types_repr}"
        )

    @override
    def get_strategies_from_examples(
        self, operation: APIOperation, feedback: FeedbackSources = NO_FEEDBACK, **kwargs: Any
    ) -> list[SearchStrategy[Case]]:
        return get_strategies_from_examples(operation, feedback=feedback, **kwargs)

    def find_operation_by_id(self, operation_id: str) -> APIOperation:
        return self._operation_lookup.find_by_id(operation_id)

    def find_operation_by_reference(self, reference: str) -> APIOperation:
        """Find an operation by a local or external reference, e.g. `#/paths/~1users~1{user_id}/patch`."""
        return self._operation_lookup.find_by_reference(reference)

    def find_operation_by_path(self, method: str, path: str) -> APIOperation | None:
        """Find the operation whose template matches a concrete path, e.g. `/users/{user_id}` for `/users/42`."""
        from werkzeug.exceptions import MethodNotAllowed, NotFound
        from werkzeug.routing import RequestRedirect

        from schemathesis.specs.openapi.stateful.inference import OperationById

        try:
            operation_ref, _ = self.analysis.inferencer._adapter.match(path, method=method.upper())
        except (NotFound, MethodNotAllowed, RequestRedirect):
            return None

        if isinstance(operation_ref, OperationById):
            return self.find_operation_by_id(operation_ref.value)
        return self.find_operation_by_reference(operation_ref.value)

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
        linked = body if isinstance(body, LinkedBody) else None
        strategy = openapi_cases(
            operation=operation,
            hooks=hooks,
            auth_storage=auth_storage,
            generation_mode=generation_mode,
            feedback=feedback,
            path_parameters=path_parameters,
            headers=headers,
            cookies=cookies,
            query=query,
            body=NOT_SET if linked is not None else body,
            media_type=media_type,
            phase=phase,
        )
        if linked is None:
            return strategy
        return linked_cases(strategy, linked, phase)

    @override
    def get_parameter_serializer(self, operation: APIOperation, location: str) -> Callable | None:
        definitions = [item.definition for item in operation.iter_parameters() if item.location == location]
        config = self.config.generation_for(operation=operation)
        if config.with_security_parameters:
            definitions.extend(
                param.definition for param in operation.security.iter_parameters() if param.location == location
            )
        if definitions:
            return self.adapter.get_parameter_serializer(definitions)
        return None

    @override
    def get_tags(self, operation: APIOperation) -> list[str] | None:
        return operation.definition.raw.get("tags")

    @override
    def get_filter_tags(self, operation: APIOperation) -> list[str] | None:
        tags = self.get_tags(operation)
        if not tags or not self.tag_ancestors:
            return tags
        expanded = dict.fromkeys(tags)
        for tag in tags:
            expanded.update(dict.fromkeys(self.tag_ancestors.get(tag, ())))
        return list(expanded)

    @cached_property
    def tag_ancestors(self) -> dict[str, list[str]]:
        """Open API 3.2 tag hierarchy: each tag with a `parent` -> its ancestors, nearest first."""
        tags = self.raw_schema.get("tags")
        if parse_spec_version(self._spec_version) < _V3_2 or not isinstance(tags, list):
            return {}
        parents = {
            tag["name"]: tag["parent"]
            for tag in tags
            if isinstance(tag, dict) and isinstance(tag.get("name"), str) and isinstance(tag.get("parent"), str)
        }
        ancestors: dict[str, list[str]] = {}
        for name in parents:
            chain: list[str] = []
            parent = parents.get(name)
            # `parent` chains may form a cycle despite the spec forbidding it.
            while parent is not None and parent != name and parent not in chain:
                chain.append(parent)
                parent = parents.get(parent)
            ancestors[name] = chain
        return ancestors

    @override
    def get_operation_id(self, operation: APIOperation) -> str | None:
        return operation.definition.raw.get("operationId")

    @override
    def is_deprecated(self, operation: APIOperation) -> bool:
        return operation.definition.raw.get("deprecated") is True

    @override
    def prepare_multipart(
        self,
        form_data: dict[str, Any],
        operation: APIOperation,
        media_type: str,
        selected_content_types: dict[str, str] | None = None,
    ) -> tuple[list | None, dict[str, Any] | None]:
        return self.adapter.prepare_multipart(operation, form_data, media_type, selected_content_types)

    @override
    def prepare_request_body(self, case: Case) -> Body:
        body = case.body
        if not isinstance(body, dict) or case.media_type is None or not media_types.is_form(case.media_type):
            return body
        alternative = case.operation.get_body_for_media_type(case.media_type)
        if alternative is not None:
            body = alternative.serialize_form_arrays(body)
        if not media_types.is_form_urlencoded(case.media_type):
            return body
        if alternative is None:
            return jsonify_python_specific_types(body)
        # Each property is serialized like a query parameter, following the media type's `encoding`
        serialize = _build_urlencoded_serializer(alternative.definition)
        return jsonify_python_specific_types(serialize(dict(body)))

    @override
    def _case_media_type(self, operation: APIOperation, body: Body, media_type: str | None) -> str | None:
        if body is not NOT_SET and media_type is None:
            return self._get_default_media_type(operation)
        return media_type

    @override
    def validate_response(
        self,
        operation: APIOperation,
        response: Response,
        *,
        case: Case | None = None,
    ) -> bool | None:
        __tracebackhide__ = True
        return validate_documented_response(self, operation, response, case)

    @override
    def documents_checked_part(self, check_name: str, operation: APIOperation, response: Response) -> bool:
        return documents_checked_part(self, check_name, operation, response)

    @override
    def is_served(self, case: Case, response: Response) -> bool:
        if super().is_served(case, response):
            return True
        # Servers refuse a method the operation does not declare.
        if response.status_code == 405 and case.method.upper() != case.operation.method.upper():
            return True
        # `default` does not say that the operation itself responds with this status.
        definition = case.operation.responses.find_by_status_code(response.status_code)
        return definition is not None and definition.status_code != "default"

    @override
    def shows_failure_is_fixed(
        self, check_name: str, case: Case, response: Response, scenario: RecordedScenario
    ) -> bool:
        return super().shows_failure_is_fixed(check_name, case, response, scenario) and checks.shows_failure_is_fixed(
            check_name, case, response, scenario
        )

    @override
    def evaluate_auth(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        return checks._openapi_ignored_auth(ctx, response, case)

    @override
    def evaluate_negative_data(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        return checks._openapi_negative_data_rejection(ctx, response, case)

    @override
    def evaluate_positive_data(self, ctx: CheckContext, response: Response, case: Case) -> bool | None:
        return checks._openapi_positive_data_acceptance(ctx, response, case)


@dataclass
class MethodMap(Mapping):
    """Operations of one path; a missing operation raises a specific error."""

    _schema: OpenApiSchema
    _resolver: Resolver
    _path: str
    _path_item: CaseInsensitiveDict
    # Path Item as declared, so its operations are found under the same keys as when loading all operations
    _raw_path_item: Mapping[str, Any]

    __slots__ = ("_schema", "_resolver", "_path", "_path_item", "_raw_path_item")

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __iter__(self) -> Iterator[str]:
        return (method for method, _ in iter_path_item_operations(self._raw_path_item))

    def _find_additional_operation(self, method: str) -> tuple[LowercaseHttpMethod, OperationObject]:
        for declared, definition in iter_path_item_operations(self._raw_path_item):
            if declared.lower() == method:
                return declared, definition
        raise KeyError(method)

    def _init_operation(self, method: str) -> APIOperation:
        method = method.lower()
        if method in LOWERCASE_HTTP_METHODS:
            operation = self._path_item[method]
        else:
            method, operation = self._find_additional_operation(method)
        loader = self._schema._operations
        try:
            return loader.load(self._path, method, operation, self._path_item, self._resolver)
        except SCHEMA_PARSING_ERRORS as exc:
            loader._raise_invalid_schema(exc, self._path, method)

    def __getitem__(self, item: str) -> APIOperation:
        try:
            return self._init_operation(item)
        except LookupError as exc:
            available_methods = ", ".join(key.upper() for key in self)
            message = f"Method `{item.upper()}` not found."
            if available_methods:
                message += f" Available methods: {available_methods}"
            raise LookupError(message) from exc


if TYPE_CHECKING:
    # mypy fails here when a method drifts from the spec-agnostic `ApiSchema` protocol.
    def _verify_api_schema_protocol(schema: OpenApiSchema) -> ApiSchema:
        return schema
